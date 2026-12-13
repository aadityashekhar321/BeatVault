import os
import re
import glob
import json
import time
import shutil
import hashlib
import logging
import tempfile
import threading
from collections import deque
from urllib.parse import quote, urlparse
from typing import Dict, Any, List, Optional, Tuple

import requests

from version import __version__, get_version_info
from platform_service import PlatformService
from duplicate_detector import DuplicateDetector
from lyrics_service import LyricsService
from downloader import DownloadWorker
from updater import UpdateChecker
import ffmpeg_bridge

logger = logging.getLogger("android_api")


class AndroidAppAPI:
    """
    Standalone Android BeatVault API backing the embedded mobile WebView UI.
    Persists settings to Android app private filesDir, manages downloads via
    DownloadWorker + JNI FFmpegKit, and scans the local mobile audio vault.
    """

    def __init__(self, app_files_dir: Optional[str] = None, default_music_dir: Optional[str] = None):
        self.version = __version__
        self._app_files_dir = os.path.abspath(
            app_files_dir or os.path.join(os.path.expanduser("~"), ".beatvault_android")
        )
        os.makedirs(self._app_files_dir, exist_ok=True)
        self._default_music_dir = os.path.abspath(
            default_music_dir or os.path.join(os.path.expanduser("~"), "Music", "BeatVault")
        )
        self._platform_service = PlatformService()
        self._update_checker = UpdateChecker(current_version=__version__)
        self.current_worker: Optional[DownloadWorker] = None
        self._worker_thread: Optional[threading.Thread] = None

        self._event_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._update_cancel_event = threading.Event()
        self._update_thread: Optional[threading.Thread] = None
        self._update_download_state: Dict[str, Any] = {
            "status": "idle",
            "version": "",
            "download_url": "",
            "file_path": "",
            "percent": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "cached": False,
            "error": "",
        }
        self._event_seq = 0
        self._events: deque = deque(maxlen=500)

    def _emit_event(self, event_name: str, data: Any) -> None:
        with self._event_lock:
            self._event_seq += 1
            self._events.append({
                "seq": self._event_seq,
                "event": event_name,
                "data": data,
            })

    def poll_events(self, since: int = 0) -> Dict[str, Any]:
        with self._event_lock:
            items = [e for e in self._events if e["seq"] > since]
            latest_seq = self._event_seq
        return {"events": items, "latest_seq": latest_seq}

    def _get_config_path(self) -> str:
        os.makedirs(self._app_files_dir, exist_ok=True)
        return os.path.join(self._app_files_dir, "settings.json")

    def get_default_folder(self) -> str:
        os.makedirs(self._default_music_dir, exist_ok=True)
        return self._default_music_dir

    def _resolve_safe_folder(self, folder_path: Optional[str]) -> str:
        if not folder_path or not isinstance(folder_path, str):
            return self.get_default_folder()
        cleaned = folder_path.strip().strip('"').strip("'")
        if not cleaned or not os.path.isabs(cleaned):
            return self.get_default_folder()
        return os.path.normpath(cleaned)

    @staticmethod
    def _sync_setting_keys(data: Dict[str, Any], fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        src = dict(fallback or {})
        src.update(data)

        def pick(snake: str, camel: str, default: Any):
            if snake in data:
                return data[snake]
            if camel in data:
                return data[camel]
            if snake in src:
                return src[snake]
            if camel in src:
                return src[camel]
            return default

        quality = str(pick("audio_quality", "audioQuality", "192"))
        src["audio_quality"] = quality
        src["audioQuality"] = quality

        target_q = str(pick("target_quality", "targetQuality", "mp3")).lower()
        if target_q not in ("mp3", "flac"):
            target_q = "mp3"
        src["target_quality"] = target_q
        src["targetQuality"] = target_q

        template = str(pick("filename_template", "filenameTemplate", "title_artist"))
        src["filename_template"] = template
        src["filenameTemplate"] = template

        try:
            conc = int(pick("concurrency", "concurrency", 2))
        except (ValueError, TypeError):
            conc = 2
        src["concurrency"] = max(1, min(conc, 4))

        embed_lyrics = bool(pick("embed_lyrics", "embedLyrics", True))
        src["embed_lyrics"] = embed_lyrics
        src["embedLyrics"] = embed_lyrics

        embed_artwork = bool(pick("embed_artwork", "embedArtwork", True))
        src["embed_artwork"] = embed_artwork
        src["embedArtwork"] = embed_artwork

        auto_skip = bool(pick("auto_skip_duplicates", "autoSkipDupes", True))
        src["auto_skip_duplicates"] = auto_skip
        src["autoSkipDupes"] = auto_skip

        accent = str(pick("theme_accent", "themeAccent", "green")).lower()
        if accent not in ("green", "cyan", "purple", "orange"):
            accent = "green"
        src["theme_accent"] = accent
        src["themeAccent"] = accent

        wifi_only = bool(pick("wifi_only", "wifiOnly", False))
        src["wifi_only"] = wifi_only
        src["wifiOnly"] = wifi_only

        export_pub = bool(pick("export_public_music", "exportPublicMusic", True))
        src["export_public_music"] = export_pub
        src["exportPublicMusic"] = export_pub

        dest = data.get("destination_folder") or data.get("destinationFolder") or src.get("destination_folder") or src.get("destinationFolder")
        if dest:
            src["destination_folder"] = dest
            src["destinationFolder"] = dest

        custom_tree = str(pick("custom_tree_uri", "customTreeUri", "") or "").strip()
        src["custom_tree_uri"] = custom_tree
        src["customTreeUri"] = custom_tree

        raw_sub = str(pick("public_subfolder", "publicSubfolder", "BeatVault") or "BeatVault")
        clean_sub = re.sub(r'[:*?"<>|]', "", raw_sub.replace("\\", "/").replace("..", "")).strip().strip("/")
        clean_sub = re.sub(r"/+", "/", clean_sub) or "BeatVault"
        src["public_subfolder"] = clean_sub
        src["publicSubfolder"] = clean_sub

        default_display = f"Music/{clean_sub}"
        disp = str(pick("destination_display", "destinationDisplay", default_display) or default_display).strip()
        if not custom_tree:
            disp = default_display
        src["destination_display"] = disp
        src["destinationDisplay"] = disp

        return src

    def get_settings(self) -> Dict[str, Any]:
        default_folder = self.get_default_folder()
        defaults = {
            "concurrency": 2,
            "audio_quality": "192",
            "target_quality": "mp3",
            "filename_template": "title_artist",
            "embed_lyrics": True,
            "embed_artwork": True,
            "auto_skip_duplicates": True,
            "theme_accent": "green",
            "wifi_only": False,
            "export_public_music": True,
            "custom_tree_uri": "",
            "public_subfolder": "BeatVault",
            "destination_display": "Music/BeatVault",
            "destination_folder": default_folder,
            "destinationFolder": default_folder,
        }
        saved: Dict[str, Any] = {}
        config_file = self._get_config_path()
        if os.path.exists(config_file):
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        saved = loaded
            except Exception as e:
                logger.warning(f"Error reading settings.json: {e}")

        merged = self._sync_setting_keys(saved, defaults)
        folder = self._resolve_safe_folder(merged.get("destination_folder") or merged.get("destinationFolder"))
        merged["destination_folder"] = folder
        merged["destinationFolder"] = folder
        return {"success": True, "settings": merged, "app_version": self.version}

    def save_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(settings, dict):
            return {"success": False, "error": "Settings must be a dictionary"}
        config_file = self._get_config_path()
        try:
            current = self.get_settings().get("settings", {})
            merged = self._sync_setting_keys(settings, current)
            raw_folder = merged.get("destination_folder") or merged.get("destinationFolder") or current.get("destination_folder")
            folder = self._resolve_safe_folder(raw_folder)
            merged["destination_folder"] = folder
            merged["destinationFolder"] = folder

            os.makedirs(folder, exist_ok=True)
            os.makedirs(os.path.dirname(config_file), exist_ok=True)
            with open(config_file, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
            return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error saving settings: {e}")
            return {"success": False, "error": str(e)}

    def load_playlist(self, url: str) -> Dict[str, Any]:
        if not url or not isinstance(url, str) or not url.strip():
            return {"success": False, "error": "Invalid or empty URL"}
        try:
            data = self._platform_service.fetch_metadata(url.strip())
            return {"success": True, "data": data}
        except Exception as e:
            logger.error(f"Error loading playlist: {e}")
            return {"success": False, "error": str(e)}

    def search_single_song(self, query: str) -> Dict[str, Any]:
        if not query or not query.strip():
            return {"success": False, "error": "Search query cannot be empty"}
        try:
            resp = requests.get(
                "https://itunes.apple.com/search",
                params={"term": query.strip(), "entity": "song", "limit": 8},
                timeout=8,
            )
            if resp.status_code != 200:
                return {"success": False, "error": f"Search returned status {resp.status_code}"}

            results = resp.json().get("results", [])
            tracks = []
            for idx, item in enumerate(results):
                dur_ms = item.get("trackTimeMillis", 0)
                sec = int(dur_ms / 1000)
                dur_fmt = f"{sec // 60}:{sec % 60:02d}" if sec > 0 else "0:00"
                artwork = item.get("artworkUrl100", "")
                if artwork:
                    artwork = artwork.replace("100x100bb", "600x600bb")
                tracks.append({
                    "index": idx + 1,
                    "id": f"direct_{item.get('trackId', idx + 1)}",
                    "title": item.get("trackName", "Unknown Title"),
                    "artist": item.get("artistName", "Unknown Artist"),
                    "album": item.get("collectionName", "Single"),
                    "duration_ms": dur_ms,
                    "duration_formatted": dur_fmt,
                    "duration": dur_fmt,
                    "cover_url": artwork,
                    "audio_preview": item.get("previewUrl", ""),
                    "status": "queued",
                    "status_message": "Ready",
                    "progress": 0,
                    "selected": True,
                    "duplicate_info": None,
                })
            return {"success": True, "tracks": tracks}
        except Exception as e:
            logger.error(f"Direct song search error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    def extract_embedded_cover_bytes(file_path: str) -> Optional[Tuple[bytes, str]]:
        try:
            ext = os.path.splitext(file_path)[1].lower()
            if ext == ".mp3":
                from mutagen.id3 import ID3
                tags = ID3(file_path)
                for frame in tags.getall("APIC"):
                    if getattr(frame, "data", None):
                        return bytes(frame.data), (getattr(frame, "mime", None) or "image/jpeg")
            elif ext == ".flac":
                from mutagen.flac import FLAC
                audio = FLAC(file_path)
                if getattr(audio, "pictures", None):
                    pic = audio.pictures[0]
                    if getattr(pic, "data", None):
                        return bytes(pic.data), (getattr(pic, "mime", None) or "image/jpeg")
            elif ext == ".m4a":
                from mutagen.mp4 import MP4, MP4Cover
                audio = MP4(file_path)
                covers = audio.tags.get("covr") if audio.tags else None
                if covers:
                    mime = "image/png" if getattr(covers[0], "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                    return bytes(covers[0]), mime
        except Exception:
            pass
        return None

    def apply_android_folder_selection(self, tree_uri: str, display_path: str = "") -> Dict[str, Any]:
        clean_uri = str(tree_uri or "").strip()
        clean_disp = str(display_path or "").strip() or "Custom Phone Folder"
        return self.save_settings({
            "custom_tree_uri": clean_uri,
            "destination_display": clean_disp,
            "export_public_music": True,
        })

    def set_public_subfolder(self, subfolder: str = "BeatVault") -> Dict[str, Any]:
        raw = str(subfolder or "BeatVault").replace("\\", "/").replace("..", "").strip().strip("/")
        clean_sub = re.sub(r'[:*?"<>|]', "", raw)
        clean_sub = re.sub(r"/+", "/", clean_sub) or "BeatVault"
        return self.save_settings({
            "custom_tree_uri": "",
            "public_subfolder": clean_sub,
            "destination_display": f"Music/{clean_sub}",
            "export_public_music": True,
        })

    def _load_json_cache(self, filename: str) -> Dict[str, Any]:
        path = os.path.join(self._app_files_dir, "cache", filename)
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_json_cache(self, filename: str, data: Dict[str, Any]) -> None:
        cache_dir = os.path.join(self._app_files_dir, "cache")
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, filename)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    def _find_saf_cache_path(self, entry: Dict[str, Any]) -> str:
        uri = str(entry.get("uri") or "")
        name = str(entry.get("name") or "audio.mp3")
        size_b = int(entry.get("size_bytes") or 0)
        mtime_ms = int(entry.get("last_modified_ms") or 0)
        ext = os.path.splitext(name)[1].lower() or ".mp3"
        digest = hashlib.sha1(f"{uri}|{size_b}|{mtime_ms}".encode("utf-8", errors="replace")).hexdigest()[:16]
        cache_dir = os.path.join(self._app_files_dir, "cache", "saf_cache")
        os.makedirs(cache_dir, exist_ok=True)
        return os.path.join(cache_dir, f"{digest}{ext}")

    def materialize_saf_uri(self, doc_uri: str) -> Optional[str]:
        if not doc_uri or not str(doc_uri).startswith("content://"):
            return None
        settings = self.get_settings().get("settings", {})
        tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        if not tree_uri:
            return None
        saf_entries = ffmpeg_bridge.list_saf_files(tree_uri)
        match = next((e for e in saf_entries if e.get("uri") == doc_uri), None)
        if not match:
            return None

        cache_path = self._find_saf_cache_path(match)
        newly_copied = False
        if not (os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0):
            ok = ffmpeg_bridge.materialize_saf_file(doc_uri, cache_path)
            if not ok or not os.path.isfile(cache_path):
                return None
            newly_copied = True

        lrc_uri = str(match.get("lrc_uri") or "")
        if lrc_uri:
            lrc_cache = f"{os.path.splitext(cache_path)[0]}.lrc"
            if not os.path.isfile(lrc_cache):
                ffmpeg_bridge.materialize_saf_file(lrc_uri, lrc_cache)

        if newly_copied:
            meta = self._inspect_local_audio_metadata(
                cache_path, str(match.get("name") or "audio.mp3"), has_lrc_default=bool(match.get("has_lrc"))
            )
            with self._meta_lock:
                cache_map = self._load_json_cache("saf_meta_cache.json")
                cache_map[doc_uri] = meta
                self._save_json_cache("saf_meta_cache.json", cache_map)

        return cache_path

    def get_lyrics(
        self,
        title: str = "",
        artist: str = "",
        duration_sec: Optional[int] = None,
        file_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not title and not file_path:
            return {"success": False, "error": "Title is required"}
        try:
            resolved_path = file_path
            if resolved_path and str(resolved_path).startswith("content://"):
                resolved_path = self.materialize_saf_uri(resolved_path) or resolved_path
            lyrics = LyricsService.fetch_lyrics(title or "", artist or "", duration_sec, file_path=resolved_path)
            if lyrics:
                return {"success": True, "lyrics": lyrics}
            return {"success": False, "error": "No lyrics found"}
        except Exception as e:
            logger.error(f"Error fetching lyrics: {e}")
            return {"success": False, "error": str(e)}

    def _get_temp_cache_paths(self) -> List[str]:
        paths: List[str] = []
        tmp_root = tempfile.gettempdir()
        for prefix in ("beatvault_dl_*", "spot_dl_*", "beatvault_cache_*"):
            paths.extend(glob.glob(os.path.join(tmp_root, prefix)))
        app_cache = os.path.join(self._app_files_dir, "cache")
        if os.path.exists(app_cache):
            paths.append(app_cache)
        return paths

    @staticmethod
    def _measure_path_bytes(path: str) -> int:
        if not path or not os.path.exists(path):
            return 0
        if os.path.isfile(path):
            try:
                return os.path.getsize(path)
            except OSError:
                return 0
        total = 0
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
        return total

    def _inspect_local_audio_metadata(self, file_path: str, file_name: str, has_lrc_default: bool = False) -> Dict[str, Any]:
        ext = os.path.splitext(file_name)[1].lower()
        stem = os.path.splitext(file_name)[0]
        clean_stem = re.sub(r"^\d+\.\s+", "", stem)
        if " - " in clean_stem:
            f_title, f_artist = [p.strip() for p in clean_stem.split(" - ", 1)]
        else:
            f_title, f_artist = clean_stem, "Unknown Artist"

        title = f_title or file_name
        artist = f_artist or "Unknown Artist"
        album = "Single"
        duration_sec = 0
        bitrate_kbps = 192
        is_flac = ext == ".flac"
        has_lrc = has_lrc_default

        if file_path and os.path.isfile(file_path):
            try:
                import mutagen
                from mutagen.id3 import ID3
                mf = mutagen.File(file_path)
                if mf is not None and getattr(mf, "info", None) is not None:
                    length = getattr(mf.info, "length", 0) or 0
                    duration_sec = int(round(length))
                    raw_br = getattr(mf.info, "bitrate", 0) or 0
                    if raw_br > 0:
                        bitrate_kbps = int(round(raw_br / 1000))
                if ext == ".mp3":
                    tags = ID3(file_path)
                    if tags.get("TIT2"):
                        title = str(tags["TIT2"].text[0])
                    if tags.get("TPE1"):
                        artist = str(tags["TPE1"].text[0])
                    if tags.get("TALB"):
                        album = str(tags["TALB"].text[0])
                    if not has_lrc and (tags.getall("SYLT") or tags.getall("USLT")):
                        has_lrc = True
                elif mf is not None and getattr(mf, "tags", None):
                    t = mf.tags
                    if t.get("title"):
                        title = str(t["title"][0])
                    if t.get("artist"):
                        artist = str(t["artist"][0])
                    if t.get("album"):
                        album = str(t["album"][0])
                    if not has_lrc and t.get("lyrics"):
                        has_lrc = True
            except Exception:
                pass

        dur_fmt = f"{duration_sec // 60}:{duration_sec % 60:02d}" if duration_sec > 0 else "0:00"
        if is_flac:
            quality_label = "FLAC Lossless"
            bitrate_kbps = max(bitrate_kbps, 900)
        else:
            ext_label = ext.lstrip(".").upper() or "MP3"
            quality_label = f"{bitrate_kbps}kbps {ext_label}" if bitrate_kbps > 0 else ext_label

        return {
            "title": title,
            "artist": artist,
            "album": album,
            "duration": dur_fmt,
            "duration_sec": duration_sec,
            "quality": quality_label,
            "bitrate": bitrate_kbps,
            "isFlac": is_flac,
            "has_lrc": has_lrc,
        }

    def get_library_tracks(self, folder_path: str = "") -> Dict[str, Any]:
        settings = self.get_settings().get("settings", {})
        folder = self._resolve_safe_folder(folder_path or settings.get("destination_folder"))
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        destination_display = str(settings.get("destination_display") or "Music/BeatVault")
        public_subfolder = str(settings.get("public_subfolder") or "BeatVault")
        cache_bytes = sum(self._measure_path_bytes(p) for p in self._get_temp_cache_paths())

        # Free disk space on target partition
        free_bytes = 0
        try:
            check_target = folder if os.path.exists(folder) else self._app_files_dir
            free_bytes = shutil.disk_usage(check_target).free
        except Exception:
            pass

        audio_exts = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
        tracks: List[Dict[str, Any]] = []
        flac_bytes = 0
        mp3_bytes = 0
        flac_count = 0
        seen_names = set()

        try:
            # 1. Scan user-selected Android SAF folder when configured
            if custom_tree_uri:
                with self._meta_lock:
                    saf_meta_map = self._load_json_cache("saf_meta_cache.json")
                saf_entries = sorted(
                    ffmpeg_bridge.list_saf_files(custom_tree_uri),
                    key=lambda e: int(e.get("last_modified_ms") or 0),
                    reverse=True,
                )
                for entry in saf_entries:
                    uri = str(entry.get("uri") or "")
                    name = str(entry.get("name") or "")
                    if not uri or not name:
                        continue
                    size_bytes = int(entry.get("size_bytes") or 0)
                    size_mb = round(size_bytes / (1024 * 1024), 2)
                    cache_candidate = self._find_saf_cache_path(entry)
                    cached_meta = saf_meta_map.get(uri) if isinstance(saf_meta_map.get(uri), dict) else None
                    if os.path.isfile(cache_candidate):
                        meta = self._inspect_local_audio_metadata(
                            cache_candidate, name, has_lrc_default=bool(entry.get("has_lrc"))
                        )
                    elif cached_meta:
                        meta = dict(cached_meta)
                        meta["has_lrc"] = bool(entry.get("has_lrc") or meta.get("has_lrc"))
                    else:
                        meta = self._inspect_local_audio_metadata(
                            "", name, has_lrc_default=bool(entry.get("has_lrc"))
                        )
                    if meta["isFlac"]:
                        flac_bytes += size_bytes
                        flac_count += 1
                    else:
                        mp3_bytes += size_bytes

                    encoded_uri = quote(uri, safe="")
                    seen_names.add(name.lower())
                    tracks.append({
                        "id": f"saf-{hashlib.md5(uri.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                        "title": meta["title"],
                        "artist": meta["artist"],
                        "album": meta["album"],
                        "duration": meta["duration"],
                        "duration_sec": meta["duration_sec"],
                        "quality": meta["quality"],
                        "bitrate": meta["bitrate"],
                        "size_bytes": size_bytes,
                        "size": size_mb,
                        "file_path": uri,
                        "destination_file": uri,
                        "saf_uri": uri,
                        "lrc_uri": str(entry.get("lrc_uri") or ""),
                        "is_saf": True,
                        "stream_url": f"/api/stream?path={encoded_uri}",
                        "cover_url": f"/api/cover?path={encoded_uri}",
                        "isFlac": meta["isFlac"],
                        "has_lrc": meta["has_lrc"],
                        "addedAt": int(entry.get("last_modified_ms") or 0),
                    })

            # 2. Scan internal vault folder for locally stored tracks
            if folder and os.path.isdir(folder):
                entries = sorted(
                    (e for e in os.scandir(folder) if e.is_file() and os.path.splitext(e.name)[1].lower() in audio_exts),
                    key=lambda e: e.stat().st_mtime,
                    reverse=True,
                )
                for entry in entries:
                    if custom_tree_uri and entry.name.lower() in seen_names:
                        continue
                    stat = entry.stat()
                    size_bytes = stat.st_size
                    size_mb = round(size_bytes / (1024 * 1024), 2)
                    stem = os.path.splitext(entry.name)[0]
                    has_lrc_disk = os.path.isfile(os.path.join(folder, f"{stem}.lrc"))
                    meta = self._inspect_local_audio_metadata(entry.path, entry.name, has_lrc_default=has_lrc_disk)

                    if meta["isFlac"]:
                        flac_bytes += size_bytes
                        flac_count += 1
                    else:
                        mp3_bytes += size_bytes

                    encoded_path = quote(entry.path, safe="")
                    tracks.append({
                        "id": f"disk-{hashlib.md5(entry.path.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                        "title": meta["title"],
                        "artist": meta["artist"],
                        "album": meta["album"],
                        "duration": meta["duration"],
                        "duration_sec": meta["duration_sec"],
                        "quality": meta["quality"],
                        "bitrate": meta["bitrate"],
                        "size_bytes": size_bytes,
                        "size": size_mb,
                        "file_path": entry.path,
                        "destination_file": entry.path,
                        "is_saf": False,
                        "stream_url": f"/api/stream?path={encoded_path}",
                        "cover_url": f"/api/cover?path={encoded_path}",
                        "isFlac": meta["isFlac"],
                        "has_lrc": meta["has_lrc"],
                        "addedAt": int(stat.st_mtime * 1000),
                    })

            return {
                "success": True,
                "folder": folder,
                "custom_tree_uri": custom_tree_uri,
                "public_subfolder": public_subfolder,
                "destination_display": destination_display,
                "tracks": tracks,
                "stats": {
                    "total_tracks": len(tracks),
                    "total_bytes": flac_bytes + mp3_bytes,
                    "flac_bytes": flac_bytes,
                    "mp3_bytes": mp3_bytes,
                    "cache_bytes": cache_bytes,
                    "free_bytes": free_bytes,
                    "flac_count": flac_count,
                },
            }
        except Exception as e:
            logger.error(f"Error scanning library: {e}")
            return {"success": False, "error": str(e)}

    def delete_library_track(self, file_path: str) -> Dict[str, Any]:
        if not file_path or not isinstance(file_path, str):
            return {"success": False, "error": "Missing file path"}

        if file_path.startswith("content://"):
            settings = self.get_settings().get("settings", {})
            tree_uri = str(settings.get("custom_tree_uri") or "").strip()
            if not tree_uri:
                return {"success": False, "error": "No custom folder configured"}
            saf_entries = ffmpeg_bridge.list_saf_files(tree_uri)
            match = next((e for e in saf_entries if e.get("uri") == file_path), None)
            if not match:
                return {"success": False, "error": "Track not found in selected folder"}
            ok = ffmpeg_bridge.delete_saf_file(file_path, str(match.get("lrc_uri") or ""))
            if not ok:
                return {"success": False, "error": "Failed to delete file from chosen phone folder"}
            cached = self._find_saf_cache_path(match)
            for c_file in (cached, f"{os.path.splitext(cached)[0]}.lrc"):
                if os.path.isfile(c_file):
                    try:
                        os.remove(c_file)
                    except Exception:
                        pass
            with self._meta_lock:
                meta_map = self._load_json_cache("saf_meta_cache.json")
                if file_path in meta_map:
                    del meta_map[file_path]
                    self._save_json_cache("saf_meta_cache.json", meta_map)
            return {"success": True}

        settings = self.get_settings().get("settings", {})
        library_dir = os.path.abspath(settings.get("destination_folder") or self.get_default_folder())
        abs_target = os.path.abspath(file_path)
        if os.path.commonpath([library_dir, abs_target]) != library_dir:
            return {"success": False, "error": "Access denied outside mobile music library"}
        try:
            fname = os.path.basename(abs_target)
            if os.path.exists(abs_target):
                os.remove(abs_target)
            lrc_path = f"{os.path.splitext(abs_target)[0]}.lrc"
            if os.path.exists(lrc_path):
                os.remove(lrc_path)
            # Also delete matching public MediaStore copy so phone Music apps stay synced
            subfolder = str(settings.get("public_subfolder") or "BeatVault")
            stored_uri = ""
            with self._meta_lock:
                ms_map = self._load_json_cache("mediastore_uri_map.json")
                entry = ms_map.pop(fname, None)
                if isinstance(entry, dict):
                    stored_uri = str(entry.get("uri") or "")
                    subfolder = str(entry.get("subfolder") or subfolder)
                    self._save_json_cache("mediastore_uri_map.json", ms_map)
            ffmpeg_bridge.delete_mediastore_track(fname, subfolder, stored_uri)
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def clear_cache(self) -> Dict[str, Any]:
        if self.current_worker and self.current_worker.stats.get("is_active"):
            return {"success": False, "error": "Finish or cancel active downloads before clearing temporary cache."}
        with self._update_lock:
            if self._update_download_state.get("status") == "downloading":
                return {"success": False, "error": "Finish or cancel app update download before clearing cache."}
        freed_bytes = 0
        for p in self._get_temp_cache_paths():
            size_before = self._measure_path_bytes(p)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=False)
                elif os.path.isfile(p):
                    os.remove(p)
                freed_bytes += size_before
            except Exception:
                pass
        return {
            "success": True,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        }

    def scan_duplicates(self, tracks: List[Dict[str, Any]], folder: str = "") -> Dict[str, Any]:
        if not isinstance(tracks, list):
            return {"success": False, "error": "Tracks must be a list"}
        settings = self.get_settings().get("settings", {})
        target_dir = self._resolve_safe_folder(folder or settings.get("destination_folder"))
        os.makedirs(target_dir, exist_ok=True)
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        saf_entries = ffmpeg_bridge.list_saf_files(custom_tree_uri) if custom_tree_uri else []
        try:
            detector = DuplicateDetector(target_dir, extra_entries=saf_entries)
            duplicate_count = 0
            results = []
            for track in tracks:
                if not isinstance(track, dict):
                    continue
                dup = detector.check_duplicate(track.get("title", ""), track.get("artist", ""))
                copy_t = dict(track)
                if dup:
                    duplicate_count += 1
                    copy_t["duplicate_info"] = dup
                    copy_t["status"] = "duplicate"
                    copy_t["status_message"] = f"Duplicate: {dup['existing_file_name']}"
                else:
                    copy_t["duplicate_info"] = None
                    copy_t["status"] = "queued"
                    copy_t["status_message"] = "Ready"
                results.append(copy_t)
            return {"success": True, "duplicate_count": duplicate_count, "tracks": results}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def start_download(
        self,
        tracks: List[Dict[str, Any]],
        destination_folder: str = "",
        playlist_title: str = "BeatVault Playlist",
        audio_quality: str = "192",
        filename_template: str = "title_artist",
        embed_lyrics: bool = True,
        save_lrc_file: bool = True,
        concurrency: int = 2,
        embed_artwork: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if self.current_worker and self.current_worker.stats.get("is_active"):
            if (self._worker_thread and not self._worker_thread.is_alive()) or self.current_worker.stats.get("is_cancelled"):
                self.current_worker.stats["is_active"] = False
            else:
                return {"success": False, "error": "A download session is already active"}

        if not tracks or not isinstance(tracks, list):
            return {"success": False, "error": "No tracks to download"}

        settings = self.get_settings().get("settings", {})
        if settings.get("wifi_only"):
            net = ffmpeg_bridge.get_network_state()
            if not net.get("connected", True):
                return {"success": False, "error": "No internet connection detected"}
            if not net.get("is_wifi", True):
                return {"success": False, "error": "Wi-Fi Only mode is enabled in Settings"}

        target_folder = self._resolve_safe_folder(destination_folder or settings.get("destination_folder"))
        os.makedirs(target_folder, exist_ok=True)

        try:
            conc_val = max(1, min(int(concurrency), 4))
        except (ValueError, TypeError):
            conc_val = int(settings.get("concurrency", 2))

        resolved_artwork = bool(settings.get("embed_artwork", True)) if embed_artwork is None else bool(embed_artwork)
        export_pub = bool(settings.get("export_public_music", True))
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        public_subfolder = str(settings.get("public_subfolder") or "BeatVault").strip() or "BeatVault"
        saf_entries = ffmpeg_bridge.list_saf_files(custom_tree_uri) if custom_tree_uri else []

        def on_progress(payload):
            self._emit_event("download_progress", payload)

        def on_track_complete(payload):
            tr = payload.get("track") if isinstance(payload, dict) else None
            if isinstance(tr, dict):
                if isinstance(tr.get("saf_meta"), dict) and tr.get("saf_uri"):
                    with self._meta_lock:
                        meta_map = self._load_json_cache("saf_meta_cache.json")
                        meta_map[tr["saf_uri"]] = tr["saf_meta"]
                        self._save_json_cache("saf_meta_cache.json", meta_map)
                elif tr.get("mediastore_uri") and tr.get("destination_file"):
                    fname = os.path.basename(str(tr["destination_file"]))
                    with self._meta_lock:
                        ms_map = self._load_json_cache("mediastore_uri_map.json")
                        ms_map[fname] = {"uri": tr["mediastore_uri"], "subfolder": public_subfolder}
                        self._save_json_cache("mediastore_uri_map.json", ms_map)
            self._emit_event("track_complete", payload)

        def on_duplicate_detected(track, dup_info):
            self._emit_event("duplicate_detected", {"track": track, "duplicate_info": dup_info})

        def on_finished(stats):
            self._emit_event("download_finished", stats)

        self.current_worker = DownloadWorker(
            tracks=tracks,
            destination_folder=target_folder,
            playlist_title=playlist_title,
            audio_quality=audio_quality,
            filename_template=filename_template,
            embed_lyrics=embed_lyrics,
            save_lrc_file=save_lrc_file,
            max_concurrency=conc_val,
            on_progress=on_progress,
            on_track_complete=on_track_complete,
            on_duplicate_detected=on_duplicate_detected,
            on_finished=on_finished,
            embed_artwork=resolved_artwork,
            export_public_music=export_pub,
            custom_tree_uri=custom_tree_uri,
            public_subfolder=public_subfolder,
            extra_saf_entries=saf_entries,
        )

        self._worker_thread = threading.Thread(target=self.current_worker.run, daemon=True)
        self._worker_thread.start()
        return {"success": True, "message": "Download started", "destination_folder": target_folder}

    def respond_duplicate(self, decision: str = "skip", apply_to_all: bool = False) -> Dict[str, Any]:
        if not self.current_worker:
            return {"success": False, "error": "No active worker"}
        norm = "replace" if decision == "overwrite" else str(decision)
        self.current_worker.provide_duplicate_decision(norm, bool(apply_to_all))
        return {"success": True}

    def pause_download(self) -> Dict[str, Any]:
        if not self.current_worker:
            return {"success": False, "error": "No active download"}
        self.current_worker.pause()
        return {"success": True}

    def resume_download(self) -> Dict[str, Any]:
        if not self.current_worker:
            return {"success": False, "error": "No active download"}
        self.current_worker.resume()
        return {"success": True}

    def cancel_download(self) -> Dict[str, Any]:
        if not self.current_worker:
            return {"success": False, "error": "No active download"}
        self.current_worker.cancel()
        return {"success": True}

    def cancel_track(self, track_id: str = "", title: str = "", artist: str = "") -> Dict[str, Any]:
        if not self.current_worker:
            return {"success": False, "error": "No active download"}
        self.current_worker.cancel_track(track_id=track_id, title=title, artist=artist)
        return {"success": True}

    def get_status(self) -> Dict[str, Any]:
        if self.current_worker:
            return {"success": True, "stats": self.current_worker.stats}
        return {"success": False, "message": "Idle"}

    def get_version_info(self) -> Dict[str, Any]:
        return {"success": True, "info": get_version_info()}

    def check_for_updates(self, manual: bool = False) -> Dict[str, Any]:
        try:
            return self._update_checker.check_for_updates(manual=manual)
        except Exception as e:
            return {
                "success": False,
                "update_available": False,
                "current_version": self.version,
                "latest_version": self.version,
                "error": str(e),
            }

    @staticmethod
    def _is_valid_apk_file(path: str, expected_size: int = 0) -> bool:
        try:
            if not path or not os.path.isfile(path):
                return False
            actual_size = os.path.getsize(path)
            if actual_size < 4:
                return False
            if expected_size > 0 and actual_size != expected_size:
                return False
            with open(path, "rb") as f:
                magic = f.read(4)
            return magic == b"PK\x03\x04"
        except OSError:
            return False

    def get_update_download_status(self) -> Dict[str, Any]:
        with self._update_lock:
            snap = dict(self._update_download_state)
        return {"success": True, "download": snap}

    def cancel_app_update(self) -> Dict[str, Any]:
        self._update_cancel_event.set()
        with self._update_lock:
            if self._update_download_state.get("status") == "downloading":
                self._update_download_state.update({"status": "cancelled", "error": "Cancelled by user"})
        return {"success": True}

    def download_app_update(
        self,
        download_url: str,
        version: str = "",
        expected_size: int = 0,
    ) -> Dict[str, Any]:
        clean_url = str(download_url or "").strip()
        if not (clean_url.startswith("https://") or clean_url.startswith("http://")):
            return {"success": False, "error": "Invalid APK download URL"}

        clean_ver = re.sub(r"[^0-9A-Za-z._-]", "", str(version or "").strip())
        parsed_name = os.path.basename(urlparse(clean_url).path or "")
        if not parsed_name.lower().endswith(".apk"):
            parsed_name = f"BeatVault-v{clean_ver or 'update'}-android.apk"
        else:
            parsed_name = re.sub(r"[^0-9A-Za-z._-]", "_", parsed_name)

        try:
            exp_size = max(0, int(expected_size or 0))
        except (ValueError, TypeError):
            exp_size = 0

        updates_dir = os.path.join(self._app_files_dir, "cache", "updates")
        os.makedirs(updates_dir, exist_ok=True)
        dest_path = os.path.join(updates_dir, parsed_name)
        part_path = f"{dest_path}.part"

        with self._update_lock:
            cur_status = self._update_download_state.get("status")
            if (
                cur_status == "downloading"
                and self._update_thread is not None
                and self._update_thread.is_alive()
            ):
                return {"success": True, "download": dict(self._update_download_state)}

            if self._is_valid_apk_file(dest_path, expected_size=exp_size):
                sz = os.path.getsize(dest_path)
                self._update_download_state = {
                    "status": "ready",
                    "version": clean_ver,
                    "download_url": clean_url,
                    "file_path": dest_path,
                    "percent": 100.0,
                    "downloaded_bytes": sz,
                    "total_bytes": sz,
                    "cached": True,
                    "error": "",
                }
                return {"success": True, "download": dict(self._update_download_state)}

            # Clean stale APKs from older updates so phone cache stays lean
            for old_name in os.listdir(updates_dir):
                old_full = os.path.join(updates_dir, old_name)
                if old_full != dest_path and os.path.isfile(old_full):
                    try:
                        os.remove(old_full)
                    except OSError:
                        pass

            self._update_cancel_event.clear()
            self._update_download_state = {
                "status": "downloading",
                "version": clean_ver,
                "download_url": clean_url,
                "file_path": dest_path,
                "percent": 0.0,
                "downloaded_bytes": 0,
                "total_bytes": exp_size,
                "cached": False,
                "error": "",
            }

        def worker():
            try:
                headers = {
                    "User-Agent": f"BeatVault-Android/{self.version}",
                    "Accept": "application/vnd.android.package-archive,application/octet-stream,*/*",
                }
                with requests.get(clean_url, headers=headers, stream=True, timeout=30) as resp:
                    resp.raise_for_status()
                    hdr_len = int(resp.headers.get("content-length") or 0)
                    total_b = hdr_len or exp_size
                    downloaded_b = 0

                    with open(part_path, "wb") as out_f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if self._update_cancel_event.is_set():
                                raise InterruptedError("Cancelled by user")
                            if not chunk:
                                continue
                            out_f.write(chunk)
                            downloaded_b += len(chunk)
                            pct = round(min(99.5, (downloaded_b / total_b) * 100.0), 1) if total_b > 0 else 0.0
                            with self._update_lock:
                                self._update_download_state.update({
                                    "downloaded_bytes": downloaded_b,
                                    "total_bytes": total_b,
                                    "percent": pct,
                                })

                if not self._is_valid_apk_file(part_path, expected_size=exp_size):
                    raise ValueError("Downloaded file is not a valid Android APK package")

                os.replace(part_path, dest_path)
                final_sz = os.path.getsize(dest_path)
                with self._update_lock:
                    self._update_download_state.update({
                        "status": "ready",
                        "file_path": dest_path,
                        "downloaded_bytes": final_sz,
                        "total_bytes": final_sz,
                        "percent": 100.0,
                        "cached": False,
                        "error": "",
                    })
            except InterruptedError:
                if os.path.isfile(part_path):
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                with self._update_lock:
                    self._update_download_state.update({
                        "status": "cancelled",
                        "error": "Download cancelled",
                    })
            except Exception as err:
                if os.path.isfile(part_path):
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                with self._update_lock:
                    self._update_download_state.update({
                        "status": "error",
                        "error": str(err),
                    })

        t = threading.Thread(target=worker, daemon=True)
        with self._update_lock:
            self._update_thread = t
        t.start()
        return self.get_update_download_status()
