import os
import re
import sys
import time
import shutil
import logging
import subprocess
import threading
import tempfile
import ipaddress
import concurrent.futures
from urllib.parse import urlparse
from typing import Dict, Any, List, Optional, Callable
import requests
import static_ffmpeg

# Ensure static ffmpeg binaries are added to PATH
try:
    static_ffmpeg.add_paths()
except Exception as e:
    logging.warning(f"Failed to add static_ffmpeg paths: {e}")

import yt_dlp
import mutagen
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, TCON, APIC, COMM

from duplicate_detector import DuplicateDetector
from lyrics_service import LyricsService

logger = logging.getLogger("downloader")


def _is_safe_cover_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


class DownloadWorker:
    _serializable = False

    def __init__(
        self,
        tracks: List[Dict[str, Any]],
        destination_folder: str,
        playlist_title: str = "Spotify Playlist",
        audio_quality: str = "192",
        filename_template: str = "title_artist",
        embed_lyrics: bool = True,
        save_lrc_file: bool = True,
        max_concurrency: int = 2,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_track_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_duplicate_detected: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]] = None,
        on_finished: Optional[Callable[[Dict[str, Any]], None]] = None,
        embed_artwork: bool = True,
        auto_skip_duplicates: bool = True,
        meta_cache_path: Optional[str] = None,
    ):
        self.tracks = tracks
        self.destination_folder = destination_folder
        self.playlist_title = playlist_title
        self.audio_quality = audio_quality  # "192" or "320"
        self.filename_template = filename_template  # "title_artist", "artist_title", "track_title_artist", "title_only"
        self.embed_lyrics = embed_lyrics
        self.save_lrc_file = save_lrc_file
        self.embed_artwork = bool(embed_artwork)
        self.auto_skip_duplicates = bool(auto_skip_duplicates)
        self.max_concurrency = max_concurrency  # strictly 2 as requested

        self.on_progress = on_progress
        self.on_track_complete = on_track_complete
        self.on_duplicate_detected = on_duplicate_detected
        self.on_finished = on_finished

        self.detector = DuplicateDetector(destination_folder, meta_cache_path=meta_cache_path)
        
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._cancelled_track_keys = set()

        # Thread synchronization locks
        self._stats_lock = threading.RLock()
        self._detector_lock = threading.Lock()
        self._duplicate_prompt_lock = threading.Lock()
        self._reserved_paths = set()
        
        self._duplicate_response_event = threading.Event()
        self._duplicate_decision = None
        self._apply_to_all_duplicates = False
        self._remembered_duplicate_decision = None
        self._active_prompt_track_key: Optional[str] = None
        self._active_prompt_track: Optional[Dict[str, Any]] = None

        self.stats = {
            "total": len(tracks),
            "completed": 0,
            "skipped": 0,
            "failed": 0,
            "cancelled": 0,
            "duplicates": 0,
            "is_active": False,
            "is_paused": False,
            "is_cancelled": False,
            "active_tracks": []
        }

    @staticmethod
    def _get_track_key(track: Dict[str, Any]) -> str:
        """Returns a stable identifier key for per-track cancellation matching."""
        if track.get("id"):
            return f"id:{track['id']}"
        title = str(track.get("title", "")).strip().lower()
        artist = str(track.get("artist", "")).strip().lower()
        if artist:
            return f"ta:{title}|{artist}"
        return f"title:{title}"

    def _is_cancelled(self, track: Optional[Dict[str, Any]] = None) -> bool:
        """Returns True if the entire queue or the specific track has been cancelled."""
        if self._stop_event.is_set():
            return True
        if track is not None:
            track_id = track.get("id")
            id_key = f"id:{track_id}" if track_id else None
            t_norm = str(track.get("title", "")).strip().lower()
            a_norm = str(track.get("artist", "")).strip().lower()
            ta_key = f"ta:{t_norm}|{a_norm}" if (t_norm and a_norm) else None
            title_key = f"title:{t_norm}" if t_norm else None
            with self._stats_lock:
                if id_key and id_key in self._cancelled_track_keys:
                    return True
                if ta_key and ta_key in self._cancelled_track_keys:
                    return True
                if title_key and title_key in self._cancelled_track_keys:
                    return True
        return False

    def _wait_if_paused(self, track: Optional[Dict[str, Any]] = None) -> bool:
        """
        Blocks cleanly while the worker is paused.
        Returns False immediately if the worker or track is cancelled while paused.
        """
        if self._is_cancelled(track):
            return False
        if not self._pause_event.is_set():
            prev_status = track.get("status", "downloading") if track is not None else "downloading"
            prev_msg = track.get("status_message", "") if track is not None else ""
            if track is not None:
                track["status"] = "paused"
                track["status_message"] = "Paused by user"
                self._emit_progress(track, track.get("progress", 0), "", "Paused")
            while not self._pause_event.is_set():
                if self._is_cancelled(track):
                    return False
                self._pause_event.wait(timeout=0.2)
            if self._is_cancelled(track):
                return False
            if track is not None:
                track["status"] = "downloading" if prev_status == "paused" else prev_status
                track["status_message"] = prev_msg if prev_msg and prev_msg != "Paused by user" else "Resuming download..."
                self._emit_progress(track, track.get("progress", 0), "", "")
        return not self._is_cancelled(track)

    def cancel(self):
        """Signals the worker to stop processing all active and remaining tracks."""
        self._stop_event.set()
        self._pause_event.set()
        self._duplicate_response_event.set()
        with self._stats_lock:
            self.stats["is_cancelled"] = True
            self.stats["is_paused"] = False
            for t in list(self.stats.get("active_tracks", [])):
                t["status"] = "cancelled"
                t["status_message"] = "Cancelled by user"

    def cancel_track(self, track_id: str = "", title: str = "", artist: str = "") -> bool:
        """Signals cancellation for a single track without stopping other queued tracks."""
        matched = False
        wake_prompt = False
        t_norm = str(title or "").strip().lower()
        a_norm = str(artist or "").strip().lower()

        with self._stats_lock:
            if track_id:
                self._cancelled_track_keys.add(f"id:{track_id}")
                matched = True
            elif t_norm and a_norm:
                self._cancelled_track_keys.add(f"ta:{t_norm}|{a_norm}")
                matched = True
            elif t_norm:
                self._cancelled_track_keys.add(f"title:{t_norm}")
                matched = True

            for t in list(self.stats.get("active_tracks", [])):
                if track_id:
                    is_match = t.get("id") == track_id
                elif t_norm and a_norm:
                    is_match = (
                        str(t.get("title", "")).strip().lower() == t_norm
                        and str(t.get("artist", "")).strip().lower() == a_norm
                    )
                elif t_norm:
                    is_match = str(t.get("title", "")).strip().lower() == t_norm
                else:
                    is_match = False

                if is_match:
                    t["status"] = "cancelled"
                    t["status_message"] = "Cancelled by user"
                    matched = True

            prompt_track = self._active_prompt_track
            if prompt_track is not None and self._is_cancelled(prompt_track):
                wake_prompt = True

        if wake_prompt:
            self._duplicate_response_event.set()
        return matched

    def pause(self):
        """Pauses downloading (blocks both queued and active downloads cleanly)."""
        self._pause_event.clear()
        with self._stats_lock:
            self.stats["is_paused"] = True
            active_snapshot = list(self.stats.get("active_tracks", []))
        for track in active_snapshot:
            if track.get("status") not in ("completed", "failed", "cancelled", "skipped"):
                track["status"] = "paused"
                track["status_message"] = "Paused by user"
                self._emit_progress(track, track.get("progress", 0), "", "Paused")

    def resume(self):
        """Resumes downloading."""
        with self._stats_lock:
            self.stats["is_paused"] = False
            active_snapshot = list(self.stats.get("active_tracks", []))
        for track in active_snapshot:
            if track.get("status") == "paused":
                track["status"] = "downloading"
                track["status_message"] = "Resuming download..."
                self._emit_progress(track, track.get("progress", 0), "", "")
        self._pause_event.set()

    def provide_duplicate_decision(self, decision: str, apply_to_all: bool = False):
        """
        Called by the UI when the user chooses how to handle a duplicate:
        decision: 'skip' | 'download_again' | 'replace'
        """
        with self._stats_lock:
            self._duplicate_decision = decision
            if apply_to_all:
                self._apply_to_all_duplicates = True
                self._remembered_duplicate_decision = decision
        self._duplicate_response_event.set()

    @staticmethod
    def _cleanup_cancelled_output(target_path: Optional[str]):
        """Removes partially or concurrently written output files for a cancelled track."""
        if not target_path:
            return
        try:
            if os.path.exists(target_path):
                os.remove(target_path)
        except OSError:
            pass
        lrc_path = f"{os.path.splitext(target_path)[0]}.lrc"
        try:
            if os.path.exists(lrc_path):
                os.remove(lrc_path)
        except OSError:
            pass

    def run(self):
        """Main execution entry using a thread pool with concurrency = 2."""
        with self._stats_lock:
            self.stats["is_active"] = True

        try:
            os.makedirs(self.destination_folder, exist_ok=True)
            with self._detector_lock:
                self._reserved_paths.clear()
                self.detector.refresh_cache()

            logger.info(f"Starting download queue with {len(self.tracks)} tracks (Concurrency: {self.max_concurrency})")

            with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_concurrency) as executor:
                futures = [executor.submit(self._process_single_track, track) for track in self.tracks]
                concurrent.futures.wait(futures)
        finally:
            with self._detector_lock:
                self._reserved_paths.clear()
            with self._stats_lock:
                self.stats["is_active"] = False
                self.stats["active_tracks"] = []

        if self.on_finished:
            with self._stats_lock:
                stats_snapshot = dict(self.stats)
                stats_snapshot["active_tracks"] = []
            self.on_finished(stats_snapshot)

    def _process_single_track(self, track: Dict[str, Any]):
        """Processes a single track through duplicate check, download, conversion, and metadata."""
        if not self._wait_if_paused(track):
            track["status"] = "cancelled"
            track["status_message"] = "Cancelled by user"
            track.pop("destination_file", None)
            with self._stats_lock:
                self.stats["cancelled"] += 1
            self._emit_track_complete(track)
            return

        track_title = track.get("title", "Unknown Title")
        track_artist = track.get("artist", "Unknown Artist")
        track_index = track.get("index", 1)
        reserved_name = ""
        target_path = ""
        allow_overwrite = False
        cancelled_now = False
        success = False

        with self._stats_lock:
            if track not in self.stats["active_tracks"]:
                self.stats["active_tracks"].append(track)

        try:
            # Step 1: Duplicate Detection
            track["status"] = "checking"
            track["status_message"] = "Checking for duplicates..."
            self._emit_progress(track, 5)

            with self._detector_lock:
                dup_info = self.detector.check_duplicate(track_title, track_artist)

            allow_copy = False

            if dup_info:
                with self._stats_lock:
                    self.stats["duplicates"] += 1
                track["duplicate_info"] = dup_info

                decision = None
                if self._apply_to_all_duplicates and self._remembered_duplicate_decision:
                    decision = self._remembered_duplicate_decision
                elif self.auto_skip_duplicates:
                    decision = "skip"
                else:
                    # Synchronize duplicate prompt so only 1 modal prompts user at a time
                    with self._duplicate_prompt_lock:
                        with self._stats_lock:
                            if self._is_cancelled(track):
                                track["status"] = "cancelled"
                                track["status_message"] = "Cancelled by user"
                                track.pop("destination_file", None)
                                if track in self.stats["active_tracks"]:
                                    self.stats["active_tracks"].remove(track)
                                self.stats["cancelled"] += 1
                                cancelled_now = True
                            elif self._apply_to_all_duplicates and self._remembered_duplicate_decision:
                                decision = self._remembered_duplicate_decision
                            elif not self.on_duplicate_detected:
                                decision = "skip"
                            else:
                                self._duplicate_decision = None
                                self._active_prompt_track_key = self._get_track_key(track)
                                self._active_prompt_track = track
                                self._duplicate_response_event.clear()
                                track["status"] = "duplicate_prompt"
                                track["status_message"] = "Duplicate detected. Awaiting decision..."

                        if cancelled_now:
                            self._emit_track_complete(track)
                            return

                        if decision is None:
                            self.on_duplicate_detected(dict(track), dict(dup_info))

                            while not self._duplicate_response_event.wait(timeout=0.25):
                                if self._is_cancelled(track):
                                    break

                            with self._stats_lock:
                                self._active_prompt_track_key = None
                                self._active_prompt_track = None
                                decision = self._duplicate_decision
                                self._duplicate_decision = None

                                if self._is_cancelled(track):
                                    track["status"] = "cancelled"
                                    track["status_message"] = "Cancelled by user"
                                    track.pop("destination_file", None)
                                    if track in self.stats["active_tracks"]:
                                        self.stats["active_tracks"].remove(track)
                                    self.stats["cancelled"] += 1
                                    cancelled_now = True

                            if cancelled_now:
                                self._emit_track_complete(track)
                                return

                logger.info(f"Duplicate decision for '{track_title}': {decision}")

                if decision == "skip":
                    track["status"] = "skipped"
                    track["status_message"] = f"Skipped (Already exists: {dup_info.get('existing_file_name', '')})"
                    track["destination_file"] = dup_info.get("existing_file_path", "")
                    with self._stats_lock:
                        self.stats["skipped"] += 1
                        if track in self.stats["active_tracks"]:
                            self.stats["active_tracks"].remove(track)
                    self._emit_track_complete(track)
                    return
                elif decision == "download_again":
                    allow_copy = True
                elif decision == "replace":
                    allow_overwrite = True
                else:
                    track["status"] = "skipped"
                    track["status_message"] = "Skipped"
                    track["destination_file"] = dup_info.get("existing_file_path", "")
                    with self._stats_lock:
                        self.stats["skipped"] += 1
                        if track in self.stats["active_tracks"]:
                            self.stats["active_tracks"].remove(track)
                    self._emit_track_complete(track)
                    return

            if not self._wait_if_paused(track):
                track["status"] = "cancelled"
                track["status_message"] = "Cancelled by user"
                track.pop("destination_file", None)
                with self._stats_lock:
                    if track in self.stats["active_tracks"]:
                        self.stats["active_tracks"].remove(track)
                    self.stats["cancelled"] += 1
                self._emit_track_complete(track)
                return

            # Step 2: Determine Safe Output Path & reserve against concurrent threads
            replaced_existing_path = ""
            with self._detector_lock:
                if allow_overwrite and dup_info:
                    orig_existing = dup_info["existing_file_path"]
                    replaced_existing_path = orig_existing
                    if os.path.splitext(orig_existing)[1].lower() == ".mp3":
                        target_path = orig_existing
                    else:
                        target_path = os.path.splitext(orig_existing)[0] + ".mp3"
                else:
                    target_path, _ = self.detector.get_destination_filename(
                        track_title,
                        track_artist,
                        track_index=track_index,
                        template=self.filename_template,
                        allow_copy=allow_copy,
                        allow_overwrite=allow_overwrite,
                        existing_names=self._reserved_paths,
                    )
                reserved_name = os.path.basename(target_path).lower()
                self._reserved_paths.add(reserved_name)

            if replaced_existing_path:
                track["_replaced_existing_path"] = replaced_existing_path
            track["destination_file"] = target_path

            # Step 3: Download, Convert & Tag
            track["status"] = "downloading"
            track["status_message"] = "Searching authorized source..."
            self._emit_progress(track, 15)

            success = self._download_and_convert(track, target_path)
            cancelled_now = self._is_cancelled(track)
            if cancelled_now and success:
                self._cleanup_cancelled_output(target_path)
                success = False

            with self._stats_lock:
                if track in self.stats["active_tracks"]:
                    self.stats["active_tracks"].remove(track)

                if cancelled_now:
                    track["status"] = "cancelled"
                    track["status_message"] = "Cancelled by user"
                    track.pop("destination_file", None)
                    self.stats["cancelled"] += 1
                elif success:
                    track["status"] = "completed"
                    track["status_message"] = "Saved to folder"
                    track["progress"] = 100
                    track["isFlac"] = os.path.splitext(target_path)[1].lower() == ".flac"
                    try:
                        size_bytes = os.path.getsize(target_path)
                        track["size_bytes"] = size_bytes
                        track["size"] = round(size_bytes / (1024 * 1024), 2)
                    except OSError:
                        pass
                    lrc_sidecar = f"{os.path.splitext(target_path)[0]}.lrc"
                    if os.path.isfile(lrc_sidecar):
                        track["has_lrc"] = True
                    dur_ms = int(track.get("duration_ms") or 0)
                    if dur_ms > 0:
                        dur_s = int(round(dur_ms / 1000.0))
                        track["duration_sec"] = dur_s
                        track["duration"] = track.get("duration_formatted") or f"{dur_s // 60}:{dur_s % 60:02d}"
                    self.stats["completed"] += 1
                else:
                    track["status"] = "failed"
                    track["status_message"] = track.get("error_message", "Download failed")
                    track.pop("destination_file", None)
                    self.stats["failed"] += 1

            with self._detector_lock:
                if reserved_name and not success:
                    self._reserved_paths.discard(reserved_name)
                if target_path and (success or cancelled_now or not allow_overwrite):
                    self.detector.update_file_in_cache(target_path)

            self._emit_track_complete(track)
        except Exception as exc:
            logger.error(f"Unexpected worker failure for '{track_title}': {exc}")
            with self._stats_lock:
                if track in self.stats["active_tracks"]:
                    self.stats["active_tracks"].remove(track)
                if self._is_cancelled(track):
                    track["status"] = "cancelled"
                    track["status_message"] = "Cancelled by user"
                    self.stats["cancelled"] += 1
                else:
                    track["status"] = "failed"
                    track["error_message"] = str(exc)
                    track["status_message"] = str(exc)
                    self.stats["failed"] += 1
                track.pop("destination_file", None)
            if reserved_name:
                with self._detector_lock:
                    self._reserved_paths.discard(reserved_name)
            self._emit_track_complete(track)

    def _emit_progress(self, track: Dict[str, Any], percent: float, speed_str: str = "", eta_str: str = ""):
        with self._stats_lock:
            track["progress"] = round(percent, 1)
            track["percent"] = track["progress"]
            track["speed"] = speed_str
            track["eta"] = eta_str
            track_copy = dict(track)
            stats_copy = dict(self.stats)
            stats_copy["active_tracks"] = [dict(t) for t in self.stats.get("active_tracks", [])]
        if self.on_progress:
            self.on_progress({
                "track": track_copy,
                "stats": stats_copy,
                "percent": track_copy["progress"],
                "speed": speed_str,
                "eta": eta_str,
                "status": track_copy.get("status", "downloading"),
                "status_message": track_copy.get("status_message", "")
            })

    def _emit_track_complete(self, track: Dict[str, Any]):
        status = str(track.get("status", "completed")).lower()
        if status in ("completed", "skipped"):
            pct = 100.0
        else:
            raw_pct = track.get("progress", track.get("percent", 0.0))
            try:
                pct = round(float(raw_pct or 0.0), 1)
            except (TypeError, ValueError):
                pct = 0.0

        with self._stats_lock:
            track["percent"] = pct
            track["progress"] = pct
            track["speed"] = ""
            track["eta"] = ""
            track_copy = dict(track)
            stats_copy = dict(self.stats)
            stats_copy["active_tracks"] = [dict(t) for t in self.stats.get("active_tracks", [])]
        if self.on_track_complete:
            self.on_track_complete({
                "track": track_copy,
                "stats": stats_copy,
                "percent": pct,
                "speed": "",
                "eta": "",
                "status": track_copy.get("status", "completed"),
                "status_message": track_copy.get("status_message", "Completed")
            })

    def _smart_find_source(self, track: Dict[str, Any]) -> str:
        """
        Smart duration matching: searches top candidates, compares duration against Spotify duration.
        GUARANTEE: If no candidate matches duration, it immediately falls back to candidate #1 so
        no song ever fails to download because of duration matching!
        """
        # Direct source URL from YouTube, SoundCloud, etc.
        if track.get("direct_source_url"):
            return track["direct_source_url"]
        title = track.get("title", "")
        artist = track.get("artist", "")
        target_duration = (track.get("duration_ms", 0) or 0) / 1000.0

        fallback_query = f"ytsearch1:{artist} - {title} audio".strip()

        # If track duration not provided, use standard search
        if target_duration < 15:
            return fallback_query

        search_query = f"ytsearch5:{artist} - {title} audio".strip()
        ydl_opts = {
            "extract_flat": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(search_query, download=False)
                entries = info.get("entries", []) if info else []

                if not entries:
                    return fallback_query

                title_lower = title.lower()
                unwanted_tags = ["live", "concert", "slowed", "reverb", "8d", "reaction", "nightcore", "sped up", "karaoke", "cover"]
                active_filter = [w for w in unwanted_tags if w not in title_lower]
                video_penalties = ("official video", "music video", "lyric video", "lyrics video", "teaser", "trailer", "shorts")

                best_url = None
                best_score = float("inf")
                smallest_diff = float("inf")

                for entry in entries:
                    if not entry:
                        continue
                    cand_title = (entry.get("title") or "").lower()
                    cand_dur = entry.get("duration") or 0

                    if any(w in cand_title for w in active_filter):
                        continue

                    if cand_dur > 0:
                        diff = abs(cand_dur - target_duration)
                        channel = str(entry.get("channel") or entry.get("uploader") or "").lower()
                        meta_blob = f"{cand_title} {channel}"
                        studio_bonus = -2.5 if ("topic" in meta_blob or "official audio" in meta_blob or "provided to youtube" in meta_blob) else 0.0
                        video_pen = 4.0 if (any(vp in cand_title for vp in video_penalties) and "video" not in title_lower) else 0.0
                        score = diff + studio_bonus + video_pen
                        if diff <= 12 and score < best_score:
                            best_score = score
                            smallest_diff = diff
                            best_url = entry.get("url") or (f"https://www.youtube.com/watch?v={entry.get('id')}" if entry.get("id") else None)

                if best_url:
                    logger.info(f"Smart duration matched for '{title}' (diff: {smallest_diff:.1f}s)")
                    return best_url

        except Exception as e:
            logger.debug(f"Smart duration match note: {e}")

        # Rock-solid fallback: returns search query
        return fallback_query

    def _download_and_convert(self, track: Dict[str, Any], final_output_path: str) -> bool:
        """
        Downloads audio using yt-dlp, extracts to MP3 via static ffmpeg,
        embeds song's original artwork & lyrics.
        """
        title = track.get("title", "")
        artist = track.get("artist", "")
        target_duration = (track.get("duration_ms", 0) or 0) / 1000.0

        if not self._wait_if_paused(track):
            track["error_message"] = "Download cancelled by user"
            return False

        # Smart source query
        query = self._smart_find_source(track)

        if not self._wait_if_paused(track):
            track["error_message"] = "Download cancelled by user"
            return False

        temp_dir = tempfile.mkdtemp(prefix="spot_dl_")
        temp_out_tmpl = os.path.join(temp_dir, "temp_audio.%(ext)s")

        def ytdl_progress_hook(d):
            if not self._wait_if_paused(track):
                raise Exception("Download cancelled by user")

            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                speed = d.get("speed") or 0
                eta = d.get("eta") or 0

                percent = (downloaded / total * 70.0) if total > 0 else 30.0
                speed_str = f"{speed / (1024 * 1024):.1f} MB/s" if speed > 1024 * 1024 else f"{speed / 1024:.0f} KB/s"
                eta_str = f"{int(eta)}s" if eta else ""

                track["status"] = "downloading"
                track["status_message"] = f"Downloading ({speed_str})"
                self._emit_progress(track, 20.0 + percent, speed_str, eta_str)

            elif status == "finished":
                track["status"] = "converting"
                track["status_message"] = "Converting audio to MP3..."
                self._emit_progress(track, 85.0)

        def ytdl_postprocessor_hook(d):
            if self._is_cancelled(track):
                raise Exception("Download cancelled by user")

        raw_quality = str(self.audio_quality or "192").strip().lower()
        mp3_quality = "320" if raw_quality in ("flac", "320", "lossless") else (raw_quality if raw_quality.isdigit() else "192")
        track["quality"] = f"{mp3_quality}kbps MP3"

        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": temp_out_tmpl,
            "continuedl": True,
            "socket_timeout": 15,
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": mp3_quality,
            }],
            "progress_hooks": [ytdl_progress_hook],
            "postprocessor_hooks": [ytdl_postprocessor_hook],
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "noplaylist": True,
        }

        try:
            yt_thumbnail = None
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(query, download=True)
                if self._is_cancelled(track):
                    track["error_message"] = "Download cancelled by user"
                    return False
                if not info:
                    track["error_message"] = "No authorized audio source found"
                    return False
                if "entries" in info:
                    entries_list = info.get("entries") or []
                    entry = next((e for e in entries_list if isinstance(e, dict)), None)
                    if entry is None:
                        track["error_message"] = "No authorized audio source found"
                        return False
                else:
                    entry = info if isinstance(info, dict) else {}
                yt_thumbnail = entry.get("thumbnail")
                if not yt_thumbnail and entry.get("thumbnails"):
                    yt_thumbnail = entry["thumbnails"][-1].get("url")

            if not self._wait_if_paused(track):
                track["error_message"] = "Download cancelled by user"
                return False

            # Locate the generated mp3 file in temp_dir
            generated_mp3 = None
            for f in os.listdir(temp_dir):
                if f.lower().endswith(".mp3"):
                    generated_mp3 = os.path.join(temp_dir, f)
                    break

            if not generated_mp3 or not os.path.exists(generated_mp3):
                track["error_message"] = "MP3 conversion failed"
                return False

            # Embed ID3 Tags (Title, Artist, Album, Song's Original Cover Art)
            track["status"] = "converting"
            track["status_message"] = "Writing MP3 ID3 metadata & original cover..."
            self._emit_progress(track, 92.0)
            self._embed_id3_tags(generated_mp3, track, yt_thumbnail=yt_thumbnail)

            if self._is_cancelled(track):
                track["error_message"] = "Download cancelled by user"
                return False

            # Ensure parent destination directory exists
            os.makedirs(os.path.dirname(os.path.abspath(final_output_path)), exist_ok=True)

            # Atomically stage and replace final destination so overwrite never corrupts or orphans partial files
            replaced_existing_path = str(track.pop("_replaced_existing_path", "") or "")
            stage_path = f"{final_output_path}.bvtmp_{os.getpid()}_{threading.get_ident()}"
            try:
                shutil.move(generated_mp3, stage_path)
                os.replace(stage_path, final_output_path)
            finally:
                if os.path.exists(stage_path):
                    try:
                        os.remove(stage_path)
                    except OSError:
                        pass

            if not os.path.exists(final_output_path) or os.path.getsize(final_output_path) <= 0:
                track["error_message"] = "Failed to verify saved file at destination"
                return False

            if (
                replaced_existing_path
                and os.path.normcase(os.path.abspath(replaced_existing_path)) != os.path.normcase(os.path.abspath(final_output_path))
                and os.path.isfile(replaced_existing_path)
            ):
                try:
                    os.remove(replaced_existing_path)
                    with self._detector_lock:
                        self.detector.update_file_in_cache(replaced_existing_path)
                    track["_replaced_file_final"] = replaced_existing_path
                except OSError:
                    pass

            # Embed Lyrics & save .lrc file independently when either option is enabled
            if (self.embed_lyrics or self.save_lrc_file) and not self._is_cancelled(track):
                track["status"] = "converting"
                track["status_message"] = "Fetching & syncing lyrics..."
                self._emit_progress(track, 96.0)
                try:
                    raw_album = str(track.get("album") or "").strip()
                    album_val = (
                        raw_album
                        if (raw_album and raw_album.lower() not in ("single", "unknown", "unknown album"))
                        else str(self.playlist_title or "").strip()
                    )
                    LyricsService.embed_lyrics_to_mp3(
                        final_output_path,
                        title,
                        artist,
                        duration_sec=int(target_duration) if target_duration > 0 else None,
                        save_lrc_file=self.save_lrc_file,
                        embed_tags=self.embed_lyrics,
                        reference_duration_sec=target_duration if target_duration > 0 else None,
                        album_name=album_val,
                        leading_silence_fn=self._detect_leading_silence_sec,
                    )
                except Exception as lyr_err:
                    logger.debug(f"Lyrics sync skipped: {lyr_err}")

            if self._is_cancelled(track):
                self._cleanup_cancelled_output(final_output_path)
                track["error_message"] = "Download cancelled by user"
                return False

            return True

        except Exception as e:
            if self._is_cancelled(track):
                logger.info(f"Download cancelled cleanly for '{title}'")
                track["error_message"] = "Download cancelled by user"
            else:
                logger.error(f"Error downloading track {title}: {e}")
                track["error_message"] = str(e)
            return False

        finally:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    @staticmethod
    def _detect_leading_silence_sec(audio_path: str) -> float:
        """Detects leading digital silence duration in seconds via FFmpeg silencedetect."""
        if not audio_path or not os.path.isfile(audio_path):
            return 0.0
        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            return 0.0
        try:
            proc = subprocess.run(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-nostats",
                    "-t",
                    "15",
                    "-i",
                    audio_path,
                    "-af",
                    "silencedetect=n=-45dB:d=0.35",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            logs = proc.stderr or ""
            m_start = re.search(r"silence_start:\s*([0-9.]+)", logs)
            m_end = re.search(r"silence_end:\s*([0-9.]+)", logs)
            if not m_start or not m_end:
                return 0.0
            start_val = float(m_start.group(1))
            end_val = float(m_end.group(1))
            if start_val <= 0.15 and end_val >= 0.45:
                return end_val
        except Exception as e:
            logger.debug(f"Leading silence inspection skipped: {e}")
        return 0.0

    def _embed_id3_tags(self, mp3_path: str, track: Dict[str, Any], yt_thumbnail: Optional[str] = None):
        """Embeds ID3v2.3 tags and the song's original artwork into the MP3."""
        try:
            audio = MP3(mp3_path, ID3=ID3)
            try:
                audio.add_tags()
            except Exception:
                pass

            title = track.get("title", "")
            artist = track.get("artist", "")
            raw_album = str(track.get("album") or "").strip()
            if raw_album and raw_album.lower() not in ("single", "unknown", "unknown album"):
                album = raw_album
            else:
                album = str(self.playlist_title or "").strip() or "BeatVault"

            if title:
                audio.tags.add(TIT2(encoding=3, text=title))
            if artist:
                audio.tags.add(TPE1(encoding=3, text=artist))
            if album:
                audio.tags.add(TALB(encoding=3, text=album))
            raw_genre = str(track.get("genre") or "").strip()
            if raw_genre and raw_genre.lower() not in ("music", "unknown", "unknown genre", "top charts", "single", "soundtrack", "vault local", "online", "disc", "misc", "other"):
                audio.tags.add(TCON(encoding=3, text=raw_genre))

            audio.tags.add(COMM(encoding=3, lang="eng", desc="Source", text="Downloaded via BeatVault"))

            # Resolve the song's original cover URL (skip redundant oEmbed lookup if already provided)
            cover_url = str(track.get("cover_url") or "").strip()
            track_uri = track.get("uri") or track.get("id") or ""
            if not cover_url and "track:" in str(track_uri):
                track_id = str(track_uri).split(":")[-1]
                try:
                    oembed_resp = requests.get(
                        f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}",
                        timeout=5
                    )
                    if oembed_resp.status_code == 200:
                        cover_url = oembed_resp.json().get("thumbnail_url", "")
                except Exception as oe_err:
                    logger.debug(f"Could not fetch Spotify track oembed cover: {oe_err}")

            if not cover_url and yt_thumbnail:
                cover_url = yt_thumbnail

            if cover_url:
                track["cover_url"] = cover_url
                if self.embed_artwork and _is_safe_cover_url(cover_url):
                    try:
                        img_resp = requests.get(cover_url, timeout=10)
                        try:
                            img_data = b""
                            raw_ct = ""
                            if img_resp.status_code == 200 and img_resp.content:
                                content_bytes = img_resp.content
                                if isinstance(content_bytes, (bytes, bytearray)) and len(content_bytes) <= 15 * 1024 * 1024:
                                    img_data = bytes(content_bytes)
                            if img_data and getattr(img_resp, "headers", None):
                                raw_ct = str(img_resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                        finally:
                            if hasattr(img_resp, "close"):
                                img_resp.close()
                        if img_data:
                            if raw_ct == "image/jpg":
                                raw_ct = "image/jpeg"

                            if raw_ct.startswith("image/"):
                                mime_type = raw_ct
                            elif img_data[:8] == b"\x89PNG\r\n\x1a\n":
                                mime_type = "image/png"
                            elif img_data[:4] == b"RIFF" and img_data[8:12] == b"WEBP":
                                mime_type = "image/webp"
                            elif "png" in cover_url.lower():
                                mime_type = "image/png"
                            elif "webp" in cover_url.lower():
                                mime_type = "image/webp"
                            else:
                                mime_type = "image/jpeg"

                            if mime_type == "image/webp":
                                try:
                                    import io
                                    from PIL import Image
                                    with Image.open(io.BytesIO(img_data)) as im:
                                        if im.mode not in ("RGB", "L"):
                                            im = im.convert("RGB")
                                        buf = io.BytesIO()
                                        im.save(buf, format="JPEG", quality=92)
                                        img_data = buf.getvalue()
                                        mime_type = "image/jpeg"
                                except Exception as conv_err:
                                    logger.debug(f"Could not convert WebP cover to JPEG: {conv_err}")

                            audio.tags.add(
                                APIC(
                                    encoding=3,
                                    mime=mime_type,
                                    type=3,  # Front Cover
                                    desc="Front Cover",
                                    data=img_data
                                )
                            )
                    except Exception as img_err:
                        logger.warning(f"Could not download song cover art: {img_err}")

            audio.save(v2_version=3)
        except Exception as e:
            logger.warning(f"Failed to embed ID3 tags: {e}")
