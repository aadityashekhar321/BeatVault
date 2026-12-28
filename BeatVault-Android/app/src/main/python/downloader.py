import os
import re
import time
import shutil
import logging
import threading
import tempfile
import ipaddress
import concurrent.futures
from urllib.parse import urlparse
from typing import Dict, Any, List, Optional, Callable

import requests
import yt_dlp
from mutagen.mp3 import MP3
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TIT2, TPE1, TALB, TCON, APIC, COMM

from duplicate_detector import DuplicateDetector
from lyrics_service import LyricsService
import ffmpeg_bridge

logger = logging.getLogger("android_downloader")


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
        playlist_title: str = "BeatVault Playlist",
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
        export_public_music: bool = True,
        custom_tree_uri: str = "",
        public_subfolder: str = "BeatVault",
        extra_saf_entries: Optional[List[Dict[str, Any]]] = None,
        auto_skip_duplicates: bool = False,
        wifi_only: bool = False,
        connectivity_check_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        on_cover_ready: Optional[Callable[[str, bytes, str], None]] = None,
        meta_cache_path: Optional[str] = None,
    ):
        self.tracks = tracks
        self.destination_folder = destination_folder
        self.playlist_title = playlist_title
        self.audio_quality = audio_quality
        self.filename_template = filename_template
        self.embed_lyrics = embed_lyrics
        self.save_lrc_file = save_lrc_file
        self.embed_artwork = bool(embed_artwork)
        self.export_public_music = bool(export_public_music)
        self.custom_tree_uri = str(custom_tree_uri or "").strip()
        self.public_subfolder = str(public_subfolder or "BeatVault").strip() or "BeatVault"
        self.extra_saf_entries = list(extra_saf_entries or [])
        self.auto_skip_duplicates = bool(auto_skip_duplicates)
        self.wifi_only = bool(wifi_only)
        self.connectivity_check_fn = connectivity_check_fn
        self.on_cover_ready = on_cover_ready
        self.max_concurrency = max(1, min(int(max_concurrency or 2), 4))

        self.on_progress = on_progress
        self.on_track_complete = on_track_complete
        self.on_duplicate_detected = on_duplicate_detected
        self.on_finished = on_finished

        self.detector = DuplicateDetector(
            destination_folder,
            extra_entries=self.extra_saf_entries,
            meta_cache_path=meta_cache_path,
        )

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._cancelled_track_keys = set()

        self._stats_lock = threading.RLock()
        self._detector_lock = threading.Lock()
        self._reserved_paths = set()
        self._duplicate_prompt_lock = threading.Lock()
        self._duplicate_state_lock = threading.Lock()
        self._waiting_duplicate_track: Optional[Dict[str, Any]] = None
        self._active_ffmpeg_keys = set()
        self._ffmpeg_other_cancel_seq = 0
        self._ffmpeg_cancel_active = 0

        self._duplicate_response_event = threading.Event()
        self._duplicate_decision = None
        self._apply_to_all_duplicates = False
        self._remembered_duplicate_decision = None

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
            "active_tracks": [],
        }

    @staticmethod
    def _get_track_key(track: Dict[str, Any]) -> str:
        if track.get("id"):
            return f"id:{track['id']}"
        title = str(track.get("title", "")).strip().lower()
        artist = str(track.get("artist", "")).strip().lower()
        return f"ta:{title}|{artist}"

    @staticmethod
    def _track_matches_keys(track: Dict[str, Any], key_set: set) -> bool:
        tid = str(track.get("id") or "").strip()
        if tid and f"id:{tid}" in key_set:
            return True
        t_norm = str(track.get("title") or "").strip().lower()
        a_norm = str(track.get("artist") or "").strip().lower()
        if t_norm and f"ta:{t_norm}|{a_norm}" in key_set:
            return True
        if t_norm and f"title:{t_norm}" in key_set:
            return True
        return False

    def _is_cancelled(self, track: Optional[Dict[str, Any]] = None) -> bool:
        if self._stop_event.is_set():
            return True
        if track is not None:
            with self._stats_lock:
                if self._track_matches_keys(track, self._cancelled_track_keys):
                    return True
        return False

    @staticmethod
    def _mark_track_paused(track: Dict[str, Any]) -> bool:
        cur_status = track.get("status", "downloading")
        if cur_status in ("completed", "failed", "cancelled", "skipped", "paused"):
            return False
        track["_pre_pause_status"] = cur_status
        track["_pre_pause_message"] = track.get("status_message", "")
        track["status"] = "paused"
        if cur_status == "checking":
            track["status_message"] = "Paused during duplicate check"
        elif cur_status == "converting":
            track["status_message"] = "Paused during conversion"
        else:
            track["status_message"] = "Paused by user"
        return True

    @staticmethod
    def _restore_track_from_pause(track: Dict[str, Any]) -> bool:
        if track.get("status") != "paused":
            return False
        prev_status = track.pop("_pre_pause_status", None) or "downloading"
        if prev_status == "paused":
            prev_status = "downloading"
        prev_msg = track.pop("_pre_pause_message", "")
        track["status"] = prev_status
        if prev_msg and not prev_msg.startswith("Paused"):
            track["status_message"] = prev_msg
        elif prev_status == "converting":
            track["status_message"] = "Resuming audio conversion..."
        elif prev_status == "checking":
            track["status_message"] = "Checking mobile library for duplicates..."
        else:
            track["status_message"] = "Resuming download..."
        return True

    def _wait_if_paused(self, track: Optional[Dict[str, Any]] = None) -> bool:
        if self._is_cancelled(track):
            return False
        if not self._pause_event.is_set():
            if track is not None:
                with self._stats_lock:
                    changed = self._mark_track_paused(track)
                if changed:
                    self._emit_progress(track, track.get("progress", 0), "", "Paused")
            while not self._pause_event.is_set():
                if self._is_cancelled(track):
                    return False
                self._pause_event.wait(timeout=0.2)
            if self._is_cancelled(track):
                return False
            if track is not None:
                with self._stats_lock:
                    restored = self._restore_track_from_pause(track)
                if restored:
                    self._emit_progress(track, track.get("progress", 0), "", "")
        return not self._is_cancelled(track)

    def _check_connectivity(self, track: Optional[Dict[str, Any]] = None) -> bool:
        if not self.wifi_only or self.connectivity_check_fn is None:
            return True
        try:
            net = self.connectivity_check_fn() or {}
        except Exception:
            return True
        if not net.get("connected", True):
            if track is not None:
                track["error_message"] = "No internet connection detected"
            return False
        if not net.get("is_wifi", True):
            if track is not None:
                track["error_message"] = "Wi-Fi Only mode is enabled (Wi-Fi disconnected)"
            return False
        return True

    def cancel(self):
        self._stop_event.set()
        self._pause_event.set()
        with self._duplicate_state_lock:
            self._waiting_duplicate_track = None
            self._duplicate_decision = None
        self._duplicate_response_event.set()
        with self._stats_lock:
            self.stats["is_cancelled"] = True
            self.stats["is_paused"] = False
            for t in list(self.stats.get("active_tracks", [])):
                t.pop("_pre_pause_status", None)
                t.pop("_pre_pause_message", None)
                t["status"] = "cancelled"
                t["status_message"] = "Cancelled by user"
        ffmpeg_bridge.cancel_active_ffmpeg()
        ffmpeg_bridge.update_foreground_notification(False, "Download cancelled", 0, 0)

    def cancel_track(self, track_id: str = "", title: str = "", artist: str = "") -> bool:
        matched = False
        should_cancel_ffmpeg = False
        should_wake_dup = False
        tid = str(track_id or "").strip()
        t_norm = str(title or "").strip().lower()
        a_norm = str(artist or "").strip().lower()

        with self._stats_lock:
            target_keys = set()
            all_known = list(self.tracks) + list(self.stats.get("active_tracks", []))
            if tid:
                target_keys.add(f"id:{tid}")
                has_exact_id = any(str(tr.get("id") or "").strip() == tid for tr in all_known)
                if not has_exact_id and t_norm:
                    if a_norm:
                        target_keys.add(f"ta:{t_norm}|{a_norm}")
                    else:
                        target_keys.add(f"title:{t_norm}")
            elif t_norm and a_norm:
                target_keys.add(f"ta:{t_norm}|{a_norm}")
            elif t_norm:
                target_keys.add(f"title:{t_norm}")

            self._cancelled_track_keys.update(target_keys)
            if any(self._track_matches_keys(tr, target_keys) for tr in self.tracks):
                matched = True

            for t in list(self.stats.get("active_tracks", [])):
                if self._track_matches_keys(t, target_keys):
                    t.pop("_pre_pause_status", None)
                    t.pop("_pre_pause_message", None)
                    t["status"] = "cancelled"
                    t["status_message"] = "Cancelled by user"
                    matched = True
                    if self._get_track_key(t) in self._active_ffmpeg_keys:
                        should_cancel_ffmpeg = True

            if should_cancel_ffmpeg:
                self._ffmpeg_other_cancel_seq += 1
                self._ffmpeg_cancel_active += 1

        with self._duplicate_state_lock:
            waiting_tr = self._waiting_duplicate_track
            if waiting_tr is not None and self._is_cancelled(waiting_tr):
                should_wake_dup = True

        if should_wake_dup:
            self._duplicate_response_event.set()
        if should_cancel_ffmpeg:
            try:
                ffmpeg_bridge.cancel_active_ffmpeg()
            finally:
                with self._stats_lock:
                    self._ffmpeg_cancel_active = max(0, self._ffmpeg_cancel_active - 1)
                    self._ffmpeg_other_cancel_seq += 1
        return matched

    def pause(self):
        self._pause_event.clear()
        with self._stats_lock:
            self.stats["is_paused"] = True
            active_snapshot = list(self.stats.get("active_tracks", []))
            to_emit = []
            for track in active_snapshot:
                if self._mark_track_paused(track):
                    to_emit.append(track)
        for track in to_emit:
            self._emit_progress(track, track.get("progress", 0), "", "Paused")
        ffmpeg_bridge.update_foreground_notification(True, "Downloads paused", self.stats["completed"], self.stats["total"])

    def resume(self):
        with self._stats_lock:
            self.stats["is_paused"] = False
            active_snapshot = list(self.stats.get("active_tracks", []))
            to_emit = []
            for track in active_snapshot:
                if self._restore_track_from_pause(track):
                    to_emit.append(track)
        for track in to_emit:
            self._emit_progress(track, track.get("progress", 0), "", "")
        self._pause_event.set()
        ffmpeg_bridge.update_foreground_notification(True, "Downloading music...", self.stats["completed"], self.stats["total"])

    def provide_duplicate_decision(self, decision: str, apply_to_all: bool = False):
        with self._duplicate_state_lock:
            self._duplicate_decision = decision
            if apply_to_all:
                self._apply_to_all_duplicates = True
                self._remembered_duplicate_decision = decision
            self._duplicate_response_event.set()

    def run(self):
        with self._stats_lock:
            self.stats["is_active"] = True

        try:
            os.makedirs(self.destination_folder, exist_ok=True)
            with self._detector_lock:
                self.detector.refresh_cache(extra_entries=list(self.extra_saf_entries))

            ffmpeg_bridge.update_foreground_notification(
                True,
                f"Preparing {len(self.tracks)} track(s)...",
                0,
                len(self.tracks),
            )

            with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_concurrency) as executor:
                futures = [executor.submit(self._process_single_track, track) for track in self.tracks]
                concurrent.futures.wait(futures)
        finally:
            with self._stats_lock:
                self.stats["is_active"] = False
                self.stats["active_tracks"] = []
                stats_snapshot = self.get_stats_snapshot()

        if not self._stop_event.is_set():
            ffmpeg_bridge.update_foreground_notification(
                False,
                f"Completed {stats_snapshot['completed']} of {stats_snapshot['total']} track(s)",
                stats_snapshot["completed"],
                stats_snapshot["total"],
            )

        if self.on_finished:
            self.on_finished(stats_snapshot)

    def get_stats_snapshot(self) -> Dict[str, Any]:
        """Returns a thread-safe snapshot of worker stats and track queue state."""
        with self._stats_lock:
            snap = dict(self.stats)
            snap["active_tracks"] = [dict(t) for t in self.stats.get("active_tracks", [])]
            queue = []
            for t in self.tracks:
                if not isinstance(t, dict):
                    continue
                queue.append({
                    "id": t.get("id") or f"{t.get('title', '')}|{t.get('artist', '')}",
                    "title": t.get("title", ""),
                    "artist": t.get("artist", ""),
                    "album": t.get("album", ""),
                    "cover_url": t.get("cover_url", ""),
                    "status": t.get("status", "queued"),
                    "status_message": t.get("status_message", ""),
                    "progress": t.get("progress", 0),
                    "quality": t.get("quality", ""),
                    "destination_file": t.get("destination_file", ""),
                })
            snap["queue"] = queue
            return snap

    def _cleanup_cancelled_outputs(self, track: Dict[str, Any], target_path: str) -> None:
        """Removes any partial or finalized output created for a cancelled track."""
        saf_uri = str(track.get("saf_uri") or "")
        ms_uri = str(track.get("mediastore_uri") or "")
        if self.custom_tree_uri and saf_uri:
            lrc_u = ""
            with self._detector_lock:
                for e in self.extra_saf_entries:
                    if e.get("uri") == saf_uri:
                        lrc_u = str(e.get("lrc_uri") or "")
                        break
                self.extra_saf_entries = [e for e in self.extra_saf_entries if e.get("uri") != saf_uri]
            try:
                ffmpeg_bridge.delete_saf_file(saf_uri, lrc_u)
            except Exception:
                pass
        elif ms_uri and target_path:
            try:
                ffmpeg_bridge.delete_mediastore_track(
                    os.path.basename(target_path), self.public_subfolder, ms_uri
                )
            except Exception:
                pass

        if target_path:
            lrc_path = f"{os.path.splitext(target_path)[0]}.lrc"
            for fpath in (target_path, lrc_path):
                if os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass

        for k in ("destination_file", "saf_uri", "mediastore_uri", "saf_meta", "_replace_saf_uri", "_replace_saf_lrc_uri", "_replace_existing_path", "_replaced_saf_uri", "_replaced_local_file", "_pre_pause_status", "_pre_pause_message"):
            track.pop(k, None)

    def _resolve_track_album(self, track: Dict[str, Any]) -> str:
        raw_album = str(track.get("album") or "").strip()
        if raw_album and raw_album.lower() not in ("unknown", "unknown album", "n/a", "none"):
            return raw_album
        fallback = str(self.playlist_title or "").strip()
        if fallback and not fallback.startswith("Search: "):
            return fallback
        return "BeatVault"

    def _target_extension(self) -> str:
        raw_quality = str(self.audio_quality or "192").strip().lower()
        return ".flac" if raw_quality in ("flac", "lossless") else ".mp3"

    def _process_single_track(self, track: Dict[str, Any]):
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
        target_ext = self._target_extension()

        with self._stats_lock:
            if track not in self.stats["active_tracks"]:
                self.stats["active_tracks"].append(track)

        track["status"] = "checking"
        track["status_message"] = "Checking mobile library for duplicates..."
        self._emit_progress(track, 5)

        with self._detector_lock:
            dup_info = self.detector.check_duplicate(track_title, track_artist)

        allow_copy = False
        allow_overwrite = False

        if dup_info:
            with self._stats_lock:
                self.stats["duplicates"] += 1
            track["duplicate_info"] = dup_info

            decision = None
            if self.auto_skip_duplicates:
                decision = "skip"
            else:
                with self._duplicate_state_lock:
                    if self._apply_to_all_duplicates and self._remembered_duplicate_decision:
                        decision = self._remembered_duplicate_decision
                if decision is None:
                    with self._duplicate_prompt_lock:
                        if self._is_cancelled(track):
                            track["status"] = "cancelled"
                            track["status_message"] = "Cancelled by user"
                            track.pop("destination_file", None)
                            with self._stats_lock:
                                if track in self.stats["active_tracks"]:
                                    self.stats["active_tracks"].remove(track)
                                self.stats["cancelled"] += 1
                            self._emit_track_complete(track)
                            return
                        with self._duplicate_state_lock:
                            if self._apply_to_all_duplicates and self._remembered_duplicate_decision:
                                decision = self._remembered_duplicate_decision
                        if decision is None and not self.on_duplicate_detected:
                            decision = "skip"
                        elif decision is None:
                            track["status"] = "duplicate_prompt"
                            track["status_message"] = "Duplicate detected. Awaiting decision..."
                            with self._duplicate_state_lock:
                                self._waiting_duplicate_track = track
                                self._duplicate_decision = None
                                self._duplicate_response_event.clear()

                            self.on_duplicate_detected(track, dup_info)

                            while True:
                                if self._is_cancelled(track):
                                    with self._duplicate_state_lock:
                                        self._waiting_duplicate_track = None
                                        self._duplicate_decision = None
                                    track["status"] = "cancelled"
                                    track["status_message"] = "Cancelled by user"
                                    track.pop("destination_file", None)
                                    with self._stats_lock:
                                        if track in self.stats["active_tracks"]:
                                            self.stats["active_tracks"].remove(track)
                                        self.stats["cancelled"] += 1
                                    self._emit_track_complete(track)
                                    return
                                with self._duplicate_state_lock:
                                    if self._duplicate_decision is not None:
                                        decision = self._duplicate_decision
                                        self._duplicate_decision = None
                                        self._waiting_duplicate_track = None
                                        break
                                    self._duplicate_response_event.clear()
                                self._duplicate_response_event.wait(timeout=0.3)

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

        with self._detector_lock:
            saf_snapshot = list(self.extra_saf_entries)
            if allow_overwrite and dup_info:
                existing_ref = str(dup_info.get("existing_file_path") or "")
                track["_replace_existing_path"] = existing_ref
                if existing_ref.startswith("content://"):
                    existing_name = dup_info.get("existing_file_name") or f"{track_title} - {track_artist}"
                    stem, _ = os.path.splitext(self.detector.sanitize_filename(existing_name))
                    target_path = os.path.join(self.destination_folder, f"{stem}{target_ext}")
                    track["_replace_saf_uri"] = existing_ref
                    matched_saf = next((e for e in saf_snapshot if e.get("uri") == existing_ref), None)
                    track["_replace_saf_lrc_uri"] = str((matched_saf or {}).get("lrc_uri") or "")
                else:
                    stem, _ = os.path.splitext(existing_ref)
                    target_path = f"{stem}{target_ext}"
            else:
                saf_names = {
                    os.path.splitext(e.get("name", ""))[0] + target_ext
                    for e in saf_snapshot
                    if e.get("name")
                }
                reserved_names = {os.path.basename(p) for p in self._reserved_paths}
                base_path, _ = self.detector.get_destination_filename(
                    track_title,
                    track_artist,
                    track_index=track_index,
                    template=self.filename_template,
                    allow_copy=allow_copy or bool(self._reserved_paths),
                    allow_overwrite=allow_overwrite,
                    existing_names=saf_names | reserved_names,
                    ext=target_ext,
                )
                target_path = base_path
            self._reserved_paths.add(os.path.abspath(target_path))

        track["destination_file"] = target_path
        track["status"] = "downloading"
        track["status_message"] = "Resolving audio stream..."
        self._emit_progress(track, 15)

        success = False
        try:
            success = self._download_and_convert(track, target_path)
        except Exception as err:
            logger.error(f"Unexpected error processing '{track_title}': {err}")
            track["error_message"] = str(err)
            success = False
        finally:
            with self._detector_lock:
                self._reserved_paths.discard(os.path.abspath(target_path))

        is_cancelled_final = self._is_cancelled(track)
        if is_cancelled_final:
            self._cleanup_cancelled_outputs(track, target_path)

        with self._stats_lock:
            if track in self.stats["active_tracks"]:
                self.stats["active_tracks"].remove(track)
            track.pop("_pre_pause_status", None)
            track.pop("_pre_pause_message", None)
            track.pop("_replace_existing_path", None)
            track.pop("_replace_saf_uri", None)
            track.pop("_replace_saf_lrc_uri", None)

            if is_cancelled_final:
                track["status"] = "cancelled"
                track["status_message"] = "Cancelled by user"
                track.pop("destination_file", None)
                self.stats["cancelled"] += 1
            elif success:
                track["status"] = "completed"
                track["status_message"] = "Saved to Mobile Vault"
                track["progress"] = 100
                self.stats["completed"] += 1
                ffmpeg_bridge.update_foreground_notification(
                    True,
                    f"Saved {track_title}",
                    self.stats["completed"],
                    self.stats["total"],
                )
            else:
                track["status"] = "failed"
                track["status_message"] = track.get("error_message", "Download failed")
                track.pop("destination_file", None)
                self.stats["failed"] += 1

        with self._detector_lock:
            self.detector.refresh_cache(extra_entries=list(self.extra_saf_entries))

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
                "status_message": track_copy.get("status_message", ""),
            })

    def _emit_track_complete(self, track: Dict[str, Any]):
        status = track.get("status", "completed")
        if status in ("completed", "skipped"):
            pct = 100.0
        else:
            pct = float(track.get("progress") or track.get("percent") or 0.0)
        with self._stats_lock:
            track["percent"] = round(pct, 1)
            track["progress"] = track["percent"]
            track["speed"] = ""
            track["eta"] = ""
            track_copy = dict(track)
            stats_copy = dict(self.stats)
            stats_copy["active_tracks"] = [dict(t) for t in self.stats.get("active_tracks", [])]
        if self.on_track_complete:
            self.on_track_complete({
                "track": track_copy,
                "stats": stats_copy,
                "percent": track_copy["percent"],
                "speed": "",
                "eta": "",
                "status": status,
                "status_message": track_copy.get("status_message", "Completed"),
            })

    def _smart_find_source_candidates(self, track: Dict[str, Any]) -> List[str]:
        """Returns prioritized stream source URLs/queries so blocked matches fail over cleanly."""
        if track.get("direct_source_url"):
            return [track["direct_source_url"]]
        title = track.get("title", "")
        artist = track.get("artist", "")
        target_duration = (track.get("duration_ms", 0) or 0) / 1000.0
        base_query = f"{artist} - {title}".strip(" -")
        fallback_query = f"ytsearch1:{base_query} audio".strip()
        topic_fallback = f"ytsearch1:{base_query} topic audio".strip()

        if target_duration < 15:
            return [fallback_query, topic_fallback]

        search_query = f"ytsearch5:{base_query} audio".strip()
        ydl_opts = {
            "extract_flat": True,
            "no_check_formats": True,
            "cachedir": False,
            "socket_timeout": 12,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }

        candidates: List[str] = []
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(search_query, download=False)
                entries = info.get("entries", []) if info else []
                if not entries:
                    return [fallback_query, topic_fallback]

                title_lower = title.lower()
                unwanted_tags = ["live", "concert", "slowed", "reverb", "8d", "reaction", "nightcore", "sped up", "karaoke", "cover"]
                active_filter = [w for w in unwanted_tags if w not in title_lower]
                video_penalties = ("official video", "music video", "lyric video", "lyrics video", "teaser", "trailer", "shorts")

                ranked_matches = []
                untimed_matches = []
                for entry in entries:
                    if not entry:
                        continue
                    cand_title = (entry.get("title") or "").lower()
                    if any(w in cand_title for w in active_filter):
                        continue
                    cand_url = entry.get("url") or (
                        f"https://www.youtube.com/watch?v={entry.get('id')}" if entry.get("id") else None
                    )
                    if not cand_url:
                        continue
                    cand_dur = entry.get("duration") or 0
                    if cand_dur > 0:
                        diff = abs(cand_dur - target_duration)
                        if diff <= 12:
                            channel = str(entry.get("channel") or entry.get("uploader") or "").lower()
                            meta_blob = f"{cand_title} {channel}"
                            studio_bonus = -2.5 if ("topic" in meta_blob or "official audio" in meta_blob or "provided to youtube" in meta_blob) else 0.0
                            video_pen = 4.0 if (any(vp in cand_title for vp in video_penalties) and "video" not in title_lower) else 0.0
                            ranked_matches.append((diff + studio_bonus + video_pen, cand_url))
                    else:
                        untimed_matches.append(cand_url)

                ranked_matches.sort(key=lambda pair: pair[0])
                for _, cand_url in ranked_matches[:2]:
                    if cand_url not in candidates:
                        candidates.append(cand_url)
                if not candidates and untimed_matches:
                    candidates.append(untimed_matches[0])
        except Exception as e:
            logger.debug(f"Duration match fallback: {e}")

        for extra_q in (fallback_query, topic_fallback):
            if extra_q not in candidates:
                candidates.append(extra_q)
        return candidates[:3]

    def _smart_find_source(self, track: Dict[str, Any]) -> str:
        return self._smart_find_source_candidates(track)[0]

    @staticmethod
    def _cleanup_temp_audio_files(temp_dir: str) -> None:
        try:
            for fname in os.listdir(temp_dir):
                fpath = os.path.join(temp_dir, fname)
                if os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
        except OSError:
            pass

    def _download_and_convert(self, track: Dict[str, Any], final_output_path: str) -> bool:
        title = track.get("title", "")
        artist = track.get("artist", "")
        album_name = self._resolve_track_album(track)
        target_duration = (track.get("duration_ms", 0) or 0) / 1000.0

        if not self._wait_if_paused(track):
            track["error_message"] = "Download cancelled by user"
            return False

        if not self._check_connectivity(track):
            return False

        candidates = self._smart_find_source_candidates(track)

        if not self._wait_if_paused(track):
            track["error_message"] = "Download cancelled by user"
            return False

        temp_dir = tempfile.mkdtemp(prefix="beatvault_dl_")
        temp_out_tmpl = os.path.join(temp_dir, "raw_audio.%(ext)s")

        raw_quality = str(self.audio_quality or "192").strip().lower()
        is_flac = raw_quality in ("flac", "lossless")
        codec = "flac" if is_flac else "mp3"
        bitrate = "320" if is_flac else (raw_quality if raw_quality.isdigit() else "192")
        track["quality"] = "FLAC Lossless" if is_flac else f"{bitrate}kbps MP3"
        track["isFlac"] = is_flac

        last_conn_check = 0.0

        def ytdl_progress_hook(d):
            nonlocal last_conn_check
            if not self._wait_if_paused(track):
                raise Exception("Download cancelled by user")

            now = time.monotonic()
            if self.wifi_only and (now - last_conn_check) >= 1.0:
                last_conn_check = now
                if not self._check_connectivity(track):
                    raise RuntimeError(track.get("error_message") or "Wi-Fi Only mode is enabled")

            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                speed = d.get("speed") or 0
                eta = d.get("eta") or 0

                percent = (downloaded / total * 60.0) if total > 0 else 30.0
                speed_str = f"{speed / (1024 * 1024):.1f} MB/s" if speed > 1024 * 1024 else f"{speed / 1024:.0f} KB/s"
                eta_str = f"{int(eta)}s" if eta else ""

                track["status"] = "downloading"
                track["status_message"] = f"Downloading ({speed_str})"
                self._emit_progress(track, 18.0 + percent, speed_str, eta_str)
            elif status == "finished":
                track["status"] = "converting"
                track["status_message"] = "Encoding FLAC Lossless..." if is_flac else f"Converting audio to {bitrate}k MP3..."
                self._emit_progress(track, 80.0)

        # Pure-Python download ONLY (zero external subprocesses) -> JNI FFmpegKit converts safely on Android 10–16.
        # Avoid overriding player_client with android_vr/android/web which triggers HTTP 403 without Deno/PO-Token;
        # let yt-dlp use built-in JS-free clients first, then fall back to HLS/M4A & alternate candidates on 403.
        base_ydl_opts: Dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": temp_out_tmpl,
            "continuedl": True,
            "retries": 5,
            "fragment_retries": 5,
            "extractor_retries": 3,
            "socket_timeout": 20,
            "cachedir": False,
            "no_color": True,
            "progress_hooks": [ytdl_progress_hook],
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "noplaylist": True,
        }

        profile_variants: List[Dict[str, Any]] = [
            {},
            {
                "format": "bestaudio[protocol*=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
                "extractor_args": {"youtube": {"player_client": ["visionos", "web_safari", "tv"]}},
                "continuedl": False,
            },
        ]

        try:
            yt_thumbnail = None
            raw_audio_file = None
            last_error: Optional[Exception] = None

            for cand_idx, cand_query in enumerate(candidates):
                for prof_idx, extra_opts in enumerate(profile_variants):
                    if not self._wait_if_paused(track):
                        track["error_message"] = "Download cancelled by user"
                        return False

                    if not self._check_connectivity(track):
                        return False

                    if cand_idx > 0 or prof_idx > 0:
                        self._cleanup_temp_audio_files(temp_dir)
                        track["status"] = "downloading"
                        track["status_message"] = "Retrying alternate audio stream..."
                        self._emit_progress(track, 16.0)
                        time.sleep(0.5)
                        if not self._wait_if_paused(track):
                            track["error_message"] = "Download cancelled by user"
                            return False

                    attempt_opts = dict(base_ydl_opts)
                    attempt_opts.update(extra_opts)
                    try:
                        with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                            info = ydl.extract_info(cand_query, download=True)
                            if self._is_cancelled(track):
                                track["error_message"] = "Download cancelled by user"
                                return False
                            if not info:
                                last_error = RuntimeError("No authorized audio source found")
                                continue
                            if "entries" in info:
                                entries_list = info.get("entries") or []
                                entry = next((e for e in entries_list if isinstance(e, dict)), None)
                                if entry is None:
                                    last_error = RuntimeError("No authorized audio source found")
                                    continue
                            else:
                                entry = info if isinstance(info, dict) else {}
                            yt_thumbnail = entry.get("thumbnail")
                            if not yt_thumbnail and entry.get("thumbnails"):
                                yt_thumbnail = entry["thumbnails"][-1].get("url")

                        for fname in os.listdir(temp_dir):
                            fpath = os.path.join(temp_dir, fname)
                            if (
                                os.path.isfile(fpath)
                                and not fname.endswith((".part", ".ytdl", ".tmp"))
                                and os.path.getsize(fpath) > 0
                            ):
                                raw_audio_file = fpath
                                break

                        if raw_audio_file:
                            break
                        last_error = RuntimeError("Audio stream download produced empty file")
                    except Exception as attempt_err:
                        if self._is_cancelled(track) or "cancelled by user" in str(attempt_err).lower():
                            track["error_message"] = "Download cancelled by user"
                            return False
                        if not self._check_connectivity(track):
                            return False
                        last_error = attempt_err
                        logger.warning(
                            f"Download attempt failed for '{title}' (candidate {cand_idx + 1}, profile {prof_idx + 1}): {attempt_err}"
                        )
                        continue

                if raw_audio_file:
                    break

            if not self._wait_if_paused(track):
                track["error_message"] = "Download cancelled by user"
                return False

            if not raw_audio_file:
                if last_error:
                    raise last_error
                track["error_message"] = "No authorized audio source found"
                return False

            track["status"] = "converting"
            track["status_message"] = "Encoding FLAC Lossless..." if is_flac else f"Converting audio to {bitrate}kbps MP3..."
            self._emit_progress(track, 84.0)

            if not self._wait_if_paused(track):
                track["error_message"] = "Download cancelled by user"
                return False

            ext = ".flac" if is_flac else ".mp3"
            converted_file = os.path.join(temp_dir, f"converted_output{ext}")
            track_key = self._get_track_key(track)
            ok = False
            err_msg = ""
            for _conv_try in range(4):
                wait_deadline = time.monotonic() + 1.0
                while True:
                    with self._stats_lock:
                        if self._ffmpeg_cancel_active <= 0:
                            self._active_ffmpeg_keys.add(track_key)
                            cancel_seq_before = self._ffmpeg_other_cancel_seq
                            break
                    if self._is_cancelled(track) or time.monotonic() >= wait_deadline:
                        with self._stats_lock:
                            self._active_ffmpeg_keys.add(track_key)
                            cancel_seq_before = self._ffmpeg_other_cancel_seq
                        break
                    time.sleep(0.05)
                if self._is_cancelled(track):
                    with self._stats_lock:
                        self._active_ffmpeg_keys.discard(track_key)
                    break
                try:
                    ok, err_msg = ffmpeg_bridge.convert_audio(raw_audio_file, converted_file, codec=codec, bitrate=bitrate)
                finally:
                    with self._stats_lock:
                        self._active_ffmpeg_keys.discard(track_key)
                        other_cancelled = (
                            self._ffmpeg_cancel_active > 0
                            or self._ffmpeg_other_cancel_seq != cancel_seq_before
                        )
                if ok or self._is_cancelled(track) or not other_cancelled:
                    break

            if self._is_cancelled(track):
                track["error_message"] = "Download cancelled by user"
                return False

            if not ok or not os.path.exists(converted_file):
                track["error_message"] = err_msg or "Audio conversion failed"
                return False

            if not self._wait_if_paused(track):
                track["error_message"] = "Download cancelled by user"
                return False

            track["status"] = "converting"
            track["status_message"] = "Embedding metadata & cover art..."
            self._emit_progress(track, 91.0)
            if isinstance(yt_thumbnail, str) and "/vi_webp/" in yt_thumbnail:
                yt_thumbnail = re.sub(
                    r"/vi_webp/([^/]+)/([^/?#]+)\.webp(\?.*)?$",
                    r"/vi/\1/\2.jpg",
                    yt_thumbnail.strip(),
                )
            cov_url = str(track.get("cover_url") or "")
            if "/vi_webp/" in cov_url:
                track["cover_url"] = re.sub(
                    r"/vi_webp/([^/]+)/([^/?#]+)\.webp(\?.*)?$",
                    r"/vi/\1/\2.jpg",
                    cov_url.strip(),
                )
            cover_data = self._embed_tags(converted_file, track, is_flac=is_flac, yt_thumbnail=yt_thumbnail)

            if self._is_cancelled(track):
                track["error_message"] = "Download cancelled by user"
                return False

            os.makedirs(os.path.dirname(os.path.abspath(final_output_path)), exist_ok=True)
            stage_path = f"{final_output_path}.bvtmp_{os.getpid()}_{threading.get_ident()}"
            try:
                shutil.move(converted_file, stage_path)
                os.replace(stage_path, final_output_path)
            finally:
                if os.path.exists(stage_path):
                    try:
                        os.remove(stage_path)
                    except OSError:
                        pass

            if not os.path.exists(final_output_path) or os.path.getsize(final_output_path) <= 0:
                track["error_message"] = "Failed to verify saved audio file"
                return False

            if (self.embed_lyrics or self.save_lrc_file) and not self._is_cancelled(track):
                track["status"] = "converting"
                track["status_message"] = "Syncing LRCLIB lyrics..."
                self._emit_progress(track, 96.0)
                try:
                    LyricsService.embed_lyrics_to_audio(
                        final_output_path,
                        title,
                        artist,
                        duration_sec=int(target_duration) if target_duration > 0 else None,
                        save_lrc_file=self.save_lrc_file,
                        embed_tags=self.embed_lyrics,
                        reference_duration_sec=target_duration if target_duration > 0 else None,
                        album_name=album_name,
                        leading_silence_fn=ffmpeg_bridge.detect_leading_silence,
                    )
                except Exception as lyr_err:
                    logger.debug(f"Lyrics sync skipped: {lyr_err}")

            lrc_path = f"{os.path.splitext(final_output_path)[0]}.lrc"
            if self._is_cancelled(track):
                for tmp_f in (final_output_path, lrc_path):
                    if os.path.isfile(tmp_f):
                        try:
                            os.remove(tmp_f)
                        except OSError:
                            pass
                track["error_message"] = "Download cancelled by user"
                return False

            # Publish to user-chosen SAF folder OR Android's public Music/<subfolder> directory
            cover_target_key = final_output_path
            old_local_path = str(track.get("_replace_existing_path") or "")
            if self.custom_tree_uri or self.export_public_music:
                ms_uri = ffmpeg_bridge.export_to_mediastore(
                    final_output_path,
                    title=title,
                    artist=artist,
                    album=album_name,
                    tree_uri=self.custom_tree_uri,
                    subfolder=self.public_subfolder,
                )
                if not ms_uri:
                    if self.custom_tree_uri:
                        for tmp_f in (final_output_path, lrc_path):
                            if os.path.isfile(tmp_f):
                                try:
                                    os.remove(tmp_f)
                                except Exception:
                                    pass
                        track["error_message"] = "Failed to export file to selected phone folder"
                        return False
                else:
                    track["mediastore_uri"] = ms_uri
                    if self.custom_tree_uri:
                        old_uri = str(track.get("_replace_saf_uri") or "")
                        old_lrc_uri = str(track.get("_replace_saf_lrc_uri") or "")
                        if old_uri and old_uri != ms_uri:
                            try:
                                ffmpeg_bridge.delete_saf_file(old_uri, old_lrc_uri)
                            except Exception:
                                pass
                            track["_replaced_saf_uri"] = old_uri
                        saved_size = os.path.getsize(final_output_path) if os.path.isfile(final_output_path) else 0
                        has_lrc_exported = os.path.isfile(lrc_path)
                        duration_s = int(round(target_duration)) if target_duration > 0 else 0
                        actual_bitrate = 900 if is_flac else (int(bitrate) if str(bitrate).isdigit() else 192)
                        try:
                            import mutagen
                            mf = mutagen.File(final_output_path)
                            if mf is not None and getattr(mf, "info", None) is not None:
                                length_val = getattr(mf.info, "length", 0) or 0
                                if length_val > 0:
                                    duration_s = int(round(length_val))
                                raw_br = getattr(mf.info, "bitrate", 0) or 0
                                if raw_br > 0 and not is_flac:
                                    actual_bitrate = int(round(raw_br / 1000))
                        except Exception:
                            pass
                        track["saf_meta"] = {
                            "uri": ms_uri,
                            "name": os.path.basename(final_output_path),
                            "title": title,
                            "artist": artist,
                            "album": album_name,
                            "genre": str(track.get("genre") or "").strip(),
                            "duration_sec": duration_s,
                            "duration": f"{duration_s // 60}:{duration_s % 60:02d}" if duration_s > 0 else "0:00",
                            "bitrate": actual_bitrate,
                            "quality": "FLAC Lossless" if is_flac else f"{actual_bitrate}kbps MP3",
                            "isFlac": is_flac,
                            "has_lrc": has_lrc_exported,
                            "size_bytes": saved_size,
                        }
                        track["saf_uri"] = ms_uri
                        track["destination_file"] = ms_uri
                        cover_target_key = ms_uri
                        exported_lrc_uri = ""
                        if has_lrc_exported:
                            exported_lrc_uri = ffmpeg_bridge.export_companion_to_tree(
                                lrc_path, self.custom_tree_uri, "application/octet-stream"
                            ) or ""
                        # Clean up internal staging file so user's chosen phone folder holds the single saved copy
                        for tmp_f in (final_output_path, lrc_path):
                            if os.path.isfile(tmp_f):
                                try:
                                    os.remove(tmp_f)
                                except Exception:
                                    pass
                        with self._detector_lock:
                            if old_uri:
                                self.extra_saf_entries = [
                                    e for e in self.extra_saf_entries if e.get("uri") != old_uri
                                ]
                            self.extra_saf_entries.append({
                                "uri": ms_uri,
                                "name": track["saf_meta"]["name"],
                                "title": title,
                                "artist": artist,
                                "genre": str(track.get("genre") or "").strip(),
                                "size_bytes": saved_size,
                                "has_lrc": has_lrc_exported,
                                "lrc_uri": exported_lrc_uri,
                            })

            # Remove replaced local / MediaStore track if its filename/extension changed (e.g. .mp3 <-> .flac)
            if old_local_path:
                try:
                    new_ext = os.path.splitext(final_output_path)[1].lower()
                    new_name_lower = os.path.basename(final_output_path).lower()
                    if old_local_path.startswith("content://"):
                        old_ms_name = str(
                            (track.get("duplicate_info") or {}).get("existing_file_name") or ""
                        ).strip()
                        old_ext = os.path.splitext(old_ms_name)[1].lower() if old_ms_name else ""
                        is_diff = (old_ms_name and old_ms_name.lower() != new_name_lower) or (old_ext and old_ext != new_ext)
                        if old_local_path != str(track.get("mediastore_uri") or "") and is_diff:
                            ffmpeg_bridge.delete_mediastore_track(
                                old_ms_name or os.path.basename(final_output_path),
                                self.public_subfolder,
                                old_local_path,
                            )
                            track["_replaced_local_file"] = old_local_path
                            with self._detector_lock:
                                self.extra_saf_entries = [
                                    e for e in self.extra_saf_entries if e.get("uri") != old_local_path
                                ]
                    elif os.path.abspath(old_local_path) != os.path.abspath(final_output_path):
                        if os.path.isfile(old_local_path):
                            os.remove(old_local_path)
                        old_lrc = f"{os.path.splitext(old_local_path)[0]}.lrc"
                        new_lrc = f"{os.path.splitext(final_output_path)[0]}.lrc"
                        if os.path.abspath(old_lrc) != os.path.abspath(new_lrc) and os.path.isfile(old_lrc):
                            os.remove(old_lrc)
                        ffmpeg_bridge.delete_mediastore_track(
                            os.path.basename(old_local_path), self.public_subfolder, ""
                        )
                        track["_replaced_local_file"] = old_local_path
                except Exception as rep_err:
                    logger.debug(f"Old file replacement cleanup warning: {rep_err}")

            if cover_data and self.on_cover_ready and not self._is_cancelled(track):
                seen_cov_keys = set()
                for ck in (cover_target_key, str(track.get("mediastore_uri") or ""), final_output_path):
                    if ck and ck not in seen_cov_keys:
                        seen_cov_keys.add(ck)
                        try:
                            self.on_cover_ready(ck, cover_data[0], cover_data[1])
                        except Exception:
                            pass

            return True

        except Exception as e:
            if self._is_cancelled(track):
                track["error_message"] = "Download cancelled by user"
            else:
                logger.error(f"Download error for '{title}': {e}")
                track["error_message"] = str(e)
            return False
        finally:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    def _resolve_cover_bytes(self, track: Dict[str, Any], yt_thumbnail: Optional[str]) -> Optional[tuple]:
        cover_url = ""
        track_uri = track.get("uri") or track.get("id") or ""
        if "track:" in str(track_uri):
            track_id = str(track_uri).split(":")[-1]
            try:
                oembed_resp = requests.get(
                    f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}",
                    timeout=5,
                )
                if oembed_resp.status_code == 200:
                    cover_url = oembed_resp.json().get("thumbnail_url", "")
            except Exception:
                pass

        if not cover_url and yt_thumbnail:
            cover_url = yt_thumbnail
        if not cover_url:
            cover_url = track.get("cover_url", "")
        if not cover_url:
            return None

        track["cover_url"] = cover_url
        if not self.embed_artwork or not _is_safe_cover_url(cover_url):
            return None

        try:
            img_resp = requests.get(cover_url, timeout=10)
            try:
                if img_resp.status_code == 200 and img_resp.content:
                    raw_bytes = bytes(img_resp.content)
                    if len(raw_bytes) > 15 * 1024 * 1024:
                        return None
                    raw_ct = ""
                    if getattr(img_resp, "headers", None):
                        raw_ct = str(img_resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if raw_ct == "image/jpg":
                        raw_ct = "image/jpeg"
                    if raw_ct.startswith("image/"):
                        mime_type = raw_ct
                    elif raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                        mime_type = "image/png"
                    elif raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
                        mime_type = "image/webp"
                    elif "png" in cover_url.lower():
                        mime_type = "image/png"
                    elif "webp" in cover_url.lower():
                        mime_type = "image/webp"
                    else:
                        mime_type = "image/jpeg"
                    return raw_bytes, mime_type
            finally:
                if hasattr(img_resp, "close"):
                    img_resp.close()
        except Exception as e:
            logger.warning(f"Cover download failed: {e}")
        return None

    def _embed_tags(
        self,
        audio_path: str,
        track: Dict[str, Any],
        is_flac: bool = False,
        yt_thumbnail: Optional[str] = None,
    ):
        title = track.get("title", "")
        artist = track.get("artist", "")
        album = self._resolve_track_album(track)
        raw_genre = str(track.get("genre") or "").strip()
        genre = raw_genre if raw_genre and raw_genre.lower() not in ("music", "unknown", "unknown genre", "top charts", "single", "soundtrack", "vault local", "online", "misc", "other") else ""
        cover_data = self._resolve_cover_bytes(track, yt_thumbnail)

        if is_flac:
            try:
                flac_audio = FLAC(audio_path)
                if title:
                    flac_audio["title"] = title
                if artist:
                    flac_audio["artist"] = artist
                if album:
                    flac_audio["album"] = album
                if genre:
                    flac_audio["genre"] = genre
                flac_audio["comment"] = "Downloaded via BeatVault Android"
                if cover_data:
                    raw_bytes, mime_type = cover_data
                    pic = Picture()
                    pic.type = 3
                    pic.mime = mime_type
                    pic.desc = "Front Cover"
                    pic.data = raw_bytes
                    flac_audio.add_picture(pic)
                flac_audio.save()
            except Exception as e:
                logger.warning(f"FLAC tag embedding failed: {e}")
            return cover_data

        try:
            mp3_audio = MP3(audio_path, ID3=ID3)
            try:
                mp3_audio.add_tags()
            except Exception:
                pass
            if title:
                mp3_audio.tags.add(TIT2(encoding=3, text=title))
            if artist:
                mp3_audio.tags.add(TPE1(encoding=3, text=artist))
            if album:
                mp3_audio.tags.add(TALB(encoding=3, text=album))
            if genre:
                mp3_audio.tags.add(TCON(encoding=3, text=genre))
            mp3_audio.tags.add(COMM(encoding=3, lang="eng", desc="Source", text="Downloaded via BeatVault Android"))
            if cover_data:
                raw_bytes, mime_type = cover_data
                mp3_audio.tags.add(APIC(encoding=3, mime=mime_type, type=3, desc="Front Cover", data=raw_bytes))
            mp3_audio.save(v2_version=3)
        except Exception as e:
            logger.warning(f"ID3 tag embedding failed: {e}")
        return cover_data
