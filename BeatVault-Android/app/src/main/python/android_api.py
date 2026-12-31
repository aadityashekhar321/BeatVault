import os
import re
import glob
import json
import copy
import math
import time
import shutil
import hashlib
import logging
import tempfile
import threading
from collections import deque
from urllib.parse import quote
from typing import Dict, Any, List, Optional, Tuple

import requests

from version import __version__, get_build_meta, get_version_info
from platform_service import PlatformService
from duplicate_detector import DuplicateDetector
from lyrics_service import LyricsService
from downloader import DownloadWorker
from updater import UpdateChecker
from stream_resolver import OnlineStreamResolver
from discover_service import DiscoverService, UserPlaylistStore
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
        self._stream_resolver = OnlineStreamResolver(verify_range=False, probe_on_refresh=True)
        self._discover_service = DiscoverService()
        self._update_checker = UpdateChecker(current_version=__version__)
        self.current_worker: Optional[DownloadWorker] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._download_session_id: int = 0

        self._event_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._playlist_store_lock = threading.Lock()
        self._playlist_store: Optional[UserPlaylistStore] = None
        self._playlist_store_path: str = ""
        self._detector_cache_lock = threading.Lock()
        self._saf_index_lock = threading.Lock()
        self._update_check_lock = threading.Lock()
        self._download_lock = threading.Lock()
        self._saf_materialize_guard = threading.Lock()
        self._saf_materialize_locks: Dict[str, threading.Lock] = {}
        self._materialized_uri_cache: Dict[str, Tuple[str, int]] = {}
        self._cached_detector: Optional[DuplicateDetector] = None
        self._cached_saf_sig: Optional[Tuple[Tuple[str, int, int], ...]] = None
        self._saf_index_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._saf_index_ttl_sec = 10.0
        self._playlist_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._playlist_cache_ttl_sec = 180.0
        self._last_update_check_ts = 0.0
        self._last_update_result: Optional[Dict[str, Any]] = None
        self._event_seq = 0
        self._events: deque = deque(maxlen=500)
        self._purge_legacy_apk_cache()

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
        resolved = os.path.realpath(cleaned)
        allowed_roots = [
            os.path.realpath(self._app_files_dir),
            os.path.realpath(self._default_music_dir),
            os.path.realpath(os.path.dirname(self._default_music_dir)),
            os.path.realpath(tempfile.gettempdir()),
            "/storage",
            "/sdcard",
            "/mnt",
        ]
        for root in allowed_roots:
            try:
                if root and os.path.commonpath([root, resolved]) == root:
                    return os.path.normpath(cleaned)
            except ValueError:
                pass
        return self.get_default_folder()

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

        save_lrc = bool(pick("save_lrc_file", "saveLrcFile", True))
        src["save_lrc_file"] = save_lrc
        src["saveLrcFile"] = save_lrc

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

        try:
            crossfade_sec = int(float(pick("crossfade_sec", "crossfadeSec", 0) or 0))
        except (TypeError, ValueError):
            crossfade_sec = 0
        crossfade_sec = max(0, min(12, crossfade_sec))
        src["crossfade_sec"] = crossfade_sec
        src["crossfadeSec"] = crossfade_sec

        gapless_enabled = bool(pick("gapless_enabled", "gaplessEnabled", True))
        src["gapless_enabled"] = gapless_enabled
        src["gaplessEnabled"] = gapless_enabled

        autoplay_radio = bool(pick("autoplay_radio", "autoplayRadio", True))
        src["autoplay_radio"] = autoplay_radio
        src["autoplayRadio"] = autoplay_radio

        # AMOLED Pure Black mode is permanently enabled across Studio Themes
        src["amoled_mode"] = True
        src["amoledMode"] = True

        compact_density = bool(pick("compact_density", "compactDensity", False))
        src["compact_density"] = compact_density
        src["compactDensity"] = compact_density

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
        clean_sub = AndroidAppAPI._sanitize_subfolder(raw_sub)
        src["public_subfolder"] = clean_sub
        src["publicSubfolder"] = clean_sub

        default_display = f"Music/{clean_sub}" if export_pub else "Private App Vault"
        disp = str(pick("destination_display", "destinationDisplay", default_display) or default_display).strip()
        if not custom_tree:
            disp = default_display
        src["destination_display"] = disp
        src["destinationDisplay"] = disp
        src.pop("storage_mode", None)
        src.pop("storageMode", None)

        raw_eq = data.get("equalizer") if "equalizer" in data else src.get("equalizer")
        fallback_eq = fallback.get("equalizer") if isinstance(fallback, dict) else None
        src["equalizer"] = AndroidAppAPI._normalize_equalizer_settings(raw_eq, fallback_eq)

        return src

    @classmethod
    def _default_equalizer_settings(cls) -> Dict[str, Any]:
        return {
            "enabled": False,
            "preset": "flat",
            "gains": [0.0, 0.0, 0.0, 0.0, 0.0],
            "preamp": 0.0,
            "autoHeadroom": True,
            "customPresets": {},
        }

    @classmethod
    def _clamp_db(cls, value: Any, low: float, high: float, default: float = 0.0) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(num):
            return default
        clamped = max(low, min(high, round(num, 1)))
        return 0.0 if abs(clamped) < 0.05 else clamped

    @classmethod
    def _normalize_equalizer_settings(cls, raw_eq: Any, fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        base = cls._default_equalizer_settings()
        if isinstance(fallback, dict):
            base.update({k: v for k, v in fallback.items() if k in base})
        data = raw_eq if isinstance(raw_eq, dict) else {}
        enabled = bool(data["enabled"]) if "enabled" in data else bool(base.get("enabled", False))
        preset = str(data.get("preset", base.get("preset", "flat")) or "flat").strip()[:40] or "flat"
        raw_gains = data.get("gains", base.get("gains", [0.0] * 5))
        if not isinstance(raw_gains, (list, tuple)):
            raw_gains = [0.0] * 5
        gains = [cls._clamp_db(raw_gains[i] if i < len(raw_gains) else 0.0, -12.0, 12.0, 0.0) for i in range(5)]
        preamp = cls._clamp_db(data.get("preamp", base.get("preamp", 0.0)), -12.0, 6.0, 0.0)
        auto_headroom = (
            bool(data["autoHeadroom"])
            if "autoHeadroom" in data
            else bool(data["auto_headroom"]) if "auto_headroom" in data else bool(base.get("autoHeadroom", True))
        )
        raw_custom = data.get("customPresets", data.get("custom_presets", base.get("customPresets", {})))
        custom_presets: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_custom, dict):
            for name, entry in list(raw_custom.items())[:8]:
                clean_name = str(name or "").strip()[:32]
                if not clean_name:
                    continue
                if isinstance(entry, dict):
                    eg, ep = entry.get("gains"), entry.get("preamp", 0.0)
                elif isinstance(entry, (list, tuple)):
                    eg, ep = entry, 0.0
                else:
                    continue
                if isinstance(eg, (list, tuple)):
                    custom_presets[clean_name] = {
                        "gains": [cls._clamp_db(eg[i] if i < len(eg) else 0.0, -12.0, 12.0, 0.0) for i in range(5)],
                        "preamp": cls._clamp_db(ep, -12.0, 6.0, 0.0),
                    }
        return {
            "enabled": enabled,
            "preset": preset,
            "gains": gains,
            "preamp": preamp,
            "autoHeadroom": auto_headroom,
            "customPresets": custom_presets,
        }

    @staticmethod
    def _sanitize_subfolder(subfolder: str = "BeatVault") -> str:
        raw = str(subfolder or "BeatVault").replace("\\", "/").replace("..", "").strip().strip("/")
        clean_sub = re.sub(r'[:*?"<>|]', "", raw)
        segments = []
        for seg in clean_sub.split("/"):
            s = seg.strip()
            if not s or all(ch == "." for ch in s):
                continue
            segments.append(s)
        return "/".join(segments) or "BeatVault"

    @staticmethod
    def _atomic_write_json(target_path: str, data: Any, indent: Optional[int] = None) -> None:
        parent = os.path.dirname(os.path.abspath(target_path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".bv_tmp_", suffix=".json", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=indent, ensure_ascii=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, target_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _default_settings_dict(self) -> Dict[str, Any]:
        default_folder = self.get_default_folder()
        return {
            "concurrency": 2,
            "audio_quality": "192",
            "target_quality": "mp3",
            "filename_template": "title_artist",
            "embed_lyrics": True,
            "save_lrc_file": True,
            "embed_artwork": True,
            "auto_skip_duplicates": True,
            "theme_accent": "green",
            "wifi_only": False,
            "crossfade_sec": 0,
            "crossfadeSec": 0,
            "gapless_enabled": True,
            "gaplessEnabled": True,
            "autoplay_radio": True,
            "autoplayRadio": True,
            "amoled_mode": True,
            "amoledMode": True,
            "compact_density": False,
            "compactDensity": False,
            "export_public_music": True,
            "custom_tree_uri": "",
            "public_subfolder": "BeatVault",
            "destination_display": "Music/BeatVault",
            "destination_folder": default_folder,
            "destinationFolder": default_folder,
            "equalizer": self._default_equalizer_settings(),
        }

    def _read_settings_unlocked(self) -> Dict[str, Any]:
        defaults = self._default_settings_dict()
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
        return merged

    def _save_settings_patch_unlocked(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        current = self._read_settings_unlocked()
        merged = self._sync_setting_keys(patch, current)
        raw_folder = merged.get("destination_folder") or merged.get("destinationFolder") or current.get("destination_folder")
        folder = self._resolve_safe_folder(raw_folder)
        merged["destination_folder"] = folder
        merged["destinationFolder"] = folder
        os.makedirs(folder, exist_ok=True)
        self._atomic_write_json(self._get_config_path(), merged, indent=2)
        return merged

    def get_settings(self) -> Dict[str, Any]:
        with self._settings_lock:
            merged = self._read_settings_unlocked()
        build_meta = get_build_meta()
        return {
            "success": True,
            "settings": merged,
            "app_version": self.version,
            "app_build_number": build_meta["build_number"],
            "app_build_commit": build_meta["build_commit"],
        }

    def save_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(settings, dict):
            return {"success": False, "error": "Settings must be a dictionary"}
        try:
            storage_keys = (
                "destination_folder", "destinationFolder",
                "custom_tree_uri", "customTreeUri",
                "public_subfolder", "publicSubfolder",
                "export_public_music", "exportPublicMusic",
                "storage_mode", "storageMode",
            )
            storage_changed = any(k in settings for k in storage_keys)
            with self._settings_lock:
                if storage_changed:
                    prev = self._read_settings_unlocked()
                    merged = self._save_settings_patch_unlocked(settings)
                    changed = any(
                        prev.get(k) != merged.get(k)
                        for k in ("destination_folder", "custom_tree_uri", "public_subfolder", "export_public_music")
                    )
                else:
                    merged = self._save_settings_patch_unlocked(settings)
                    changed = False
            if changed:
                self._invalidate_storage_caches()
            return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error saving settings: {e}")
            return {"success": False, "error": str(e)}

    def reset_settings(self) -> Dict[str, Any]:
        """Restores factory default Android settings without deleting downloaded music."""
        defaults = self._default_settings_dict()
        with self._saf_index_lock:
            self._saf_index_cache.clear()
        with self._detector_cache_lock:
            self._cached_detector = None
            self._cached_saf_sig = None
        return self.save_settings(defaults)

    def load_playlist(self, url: str, force_refresh: bool = False) -> Dict[str, Any]:
        if not url or not isinstance(url, str) or not url.strip():
            return {"success": False, "error": "Invalid or empty URL"}
        clean_url = url.strip()
        now = time.monotonic()
        if not force_refresh:
            with self._meta_lock:
                cached = self._playlist_cache.get(clean_url)
                if cached and (now - cached[0]) <= self._playlist_cache_ttl_sec:
                    return {"success": True, "data": copy.deepcopy(cached[1]), "cached": True}
        try:
            data = self._platform_service.fetch_metadata(clean_url)
            if not data.get("is_truncated"):
                with self._meta_lock:
                    if len(self._playlist_cache) >= 12:
                        oldest_key = min(self._playlist_cache, key=lambda k: self._playlist_cache[k][0])
                        self._playlist_cache.pop(oldest_key, None)
                    self._playlist_cache[clean_url] = (time.monotonic(), copy.deepcopy(data))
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
                    "genre": str(item.get("primaryGenreName") or "").strip(),
                    "release_date": str(item.get("releaseDate") or "")[:10],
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

    def _invalidate_storage_caches(self) -> None:
        with self._saf_index_lock:
            self._saf_index_cache.clear()
        with self._detector_cache_lock:
            self._cached_detector = None
            self._cached_saf_sig = None

    def apply_android_folder_selection(self, tree_uri: str, display_path: str = "") -> Dict[str, Any]:
        clean_uri = str(tree_uri or "").strip()
        clean_disp = str(display_path or "").strip() or "Custom Phone Folder"
        self._invalidate_storage_caches()
        return self.save_settings({
            "custom_tree_uri": clean_uri,
            "destination_display": clean_disp,
            "export_public_music": True,
        })

    def set_public_subfolder(
        self,
        subfolder: str = "BeatVault",
        export_public: Optional[bool] = None,
    ) -> Dict[str, Any]:
        clean_sub = self._sanitize_subfolder(subfolder)
        try:
            with self._settings_lock:
                current = self._read_settings_unlocked()
                if export_public is not None:
                    resolved_export = bool(export_public)
                else:
                    was_saf = bool(str(current.get("custom_tree_uri") or "").strip())
                    resolved_export = True if was_saf else bool(current.get("export_public_music", True))
                display = f"Music/{clean_sub}" if resolved_export else "Private App Vault"
                merged = self._save_settings_patch_unlocked({
                    "custom_tree_uri": "",
                    "public_subfolder": clean_sub,
                    "destination_display": display,
                    "export_public_music": resolved_export,
                })
            self._invalidate_storage_caches()
            return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error setting public subfolder: {e}")
            return {"success": False, "error": str(e)}

    def sync_android_storage_config(
        self,
        tree_uri: str = "",
        display_path: str = "",
        public_subfolder: str = "BeatVault",
        mode: str = "",
    ) -> Dict[str, Any]:
        """Synchronizes Android native storage config without overwriting Private Vault mode."""
        clean_uri = str(tree_uri or "").strip()
        clean_sub = self._sanitize_subfolder(public_subfolder)
        norm_mode = str(mode or "").strip().lower()
        try:
            with self._settings_lock:
                current = self._read_settings_unlocked()
                if norm_mode == "private" or (not clean_uri and not current.get("export_public_music", True) and norm_mode == ""):
                    if norm_mode == "private":
                        patch = {
                            "custom_tree_uri": "",
                            "public_subfolder": clean_sub,
                            "export_public_music": False,
                            "destination_display": "Private App Vault",
                        }
                    else:
                        preserved_export = bool(current.get("export_public_music", True))
                        patch = {
                            "custom_tree_uri": "",
                            "public_subfolder": clean_sub,
                            "export_public_music": preserved_export,
                            "destination_display": f"Music/{clean_sub}" if preserved_export else "Private App Vault",
                        }
                elif clean_uri:
                    clean_disp = str(display_path or "").strip() or "Custom Phone Folder"
                    patch = {
                        "custom_tree_uri": clean_uri,
                        "destination_display": clean_disp,
                        "public_subfolder": clean_sub,
                        "export_public_music": True,
                    }
                else:
                    preserved_export = True if norm_mode in ("public", "mediastore") else bool(current.get("export_public_music", True))
                    patch = {
                        "custom_tree_uri": "",
                        "public_subfolder": clean_sub,
                        "export_public_music": preserved_export,
                        "destination_display": f"Music/{clean_sub}" if preserved_export else "Private App Vault",
                    }
                merged = self._save_settings_patch_unlocked(patch)
            self._invalidate_storage_caches()
            return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error syncing storage config: {e}")
            return {"success": False, "error": str(e)}

    def set_storage_mode(
        self,
        mode: str = "public",
        subfolder: str = "",
        tree_uri: str = "",
        display_path: str = "",
    ) -> Dict[str, Any]:
        """Unified storage mode switcher supporting 'public', 'private', and 'saf'."""
        norm_mode = str(mode or "").strip().lower()
        try:
            with self._settings_lock:
                current = self._read_settings_unlocked()
                clean_sub = self._sanitize_subfolder(subfolder or current.get("public_subfolder") or "BeatVault")
                if norm_mode == "saf":
                    clean_uri = str(tree_uri or "").strip()
                    if not clean_uri:
                        return {"success": False, "error": "tree_uri is required for SAF storage mode"}
                    clean_disp = str(display_path or "").strip() or "Custom Phone Folder"
                    patch = {
                        "custom_tree_uri": clean_uri,
                        "destination_display": clean_disp,
                        "public_subfolder": clean_sub,
                        "export_public_music": True,
                    }
                elif norm_mode == "private":
                    patch = {
                        "custom_tree_uri": "",
                        "public_subfolder": clean_sub,
                        "export_public_music": False,
                        "destination_display": "Private App Vault",
                    }
                elif norm_mode in ("public", "mediastore"):
                    patch = {
                        "custom_tree_uri": "",
                        "public_subfolder": clean_sub,
                        "export_public_music": True,
                        "destination_display": f"Music/{clean_sub}",
                    }
                else:
                    return {"success": False, "error": f"Unsupported storage mode: {mode}"}
                merged = self._save_settings_patch_unlocked(patch)
            self._invalidate_storage_caches()
            return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error setting storage mode: {e}")
            return {"success": False, "error": str(e)}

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
            self._atomic_write_json(path, data)
        except Exception:
            pass

    def _cover_cache_dir(self) -> str:
        path = os.path.join(self._app_files_dir, "cache", "cover_cache")
        os.makedirs(path, exist_ok=True)
        return path

    @staticmethod
    def _cover_cache_digest(key_path: str) -> str:
        raw = str(key_path or "")
        norm = raw if raw.startswith("content://") else os.path.abspath(raw)
        return hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:20]

    def get_cached_cover(self, key_path: str) -> Optional[Tuple[bytes, str]]:
        if not key_path:
            return None
        cover_dir = os.path.join(self._app_files_dir, "cache", "cover_cache")
        if not os.path.isdir(cover_dir):
            return None
        digest = self._cover_cache_digest(key_path)
        for ext, mime in ((".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
            cand = os.path.join(cover_dir, f"{digest}{ext}")
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                try:
                    with open(cand, "rb") as f:
                        data = f.read()
                    if data:
                        return data, mime
                except OSError:
                    pass
        return None

    def save_cached_cover(self, key_path: str, img_bytes: bytes, mime: str = "image/jpeg") -> None:
        if not key_path or not img_bytes:
            return
        cover_dir = self._cover_cache_dir()
        digest = self._cover_cache_digest(key_path)
        lower_mime = str(mime or "").lower()
        target_ext = ".png" if "png" in lower_mime else (".webp" if "webp" in lower_mime else ".jpg")
        for ext in (".jpg", ".png", ".webp"):
            if ext != target_ext:
                stale = os.path.join(cover_dir, f"{digest}{ext}")
                if os.path.isfile(stale):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
        target = os.path.join(cover_dir, f"{digest}{target_ext}")
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".cov_", suffix=target_ext, dir=cover_dir)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(img_bytes)
                os.replace(tmp_path, target)
            except Exception:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
        except Exception:
            pass

    def _delete_cached_cover(self, key_path: str) -> None:
        if not key_path:
            return
        cover_dir = os.path.join(self._app_files_dir, "cache", "cover_cache")
        if not os.path.isdir(cover_dir):
            return
        digest = self._cover_cache_digest(key_path)
        for ext in (".jpg", ".png", ".webp"):
            cand = os.path.join(cover_dir, f"{digest}{ext}")
            if os.path.isfile(cand):
                try:
                    os.remove(cand)
                except OSError:
                    pass

    def _list_saf_files_cached(self, tree_uri: str, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if not tree_uri:
            return []
        now = time.monotonic()
        if not force_refresh:
            with self._saf_index_lock:
                cached = self._saf_index_cache.get(tree_uri)
                if cached and (now - cached[0]) <= self._saf_index_ttl_sec:
                    return list(cached[1])
        entries = ffmpeg_bridge.list_saf_files(tree_uri)
        with self._saf_index_lock:
            self._saf_index_cache[tree_uri] = (time.monotonic(), list(entries))
        return entries

    def _query_owned_mediastore_audio(self, subfolder: str) -> List[Dict[str, Any]]:
        host = getattr(ffmpeg_bridge, "_android_host", None)
        if host is not None and hasattr(host, "queryOwnedMediaStoreAudioJson"):
            try:
                raw = str(host.queryOwnedMediaStoreAudioJson(subfolder or "BeatVault") or "[]")
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, list) else []
            except Exception as e:
                logger.warning(f"queryOwnedMediaStoreAudioJson warning: {e}")
                return []
        custom_fn = getattr(ffmpeg_bridge, "_mediastore_querier", None)
        if callable(custom_fn):
            try:
                items = custom_fn(subfolder or "BeatVault")
                return list(items) if items else []
            except Exception:
                return []
        return []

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
        import tempfile

        if not doc_uri or not str(doc_uri).startswith("content://"):
            return None
        doc_uri_str = str(doc_uri).strip()
        with self._saf_materialize_guard:
            cached_entry = self._materialized_uri_cache.get(doc_uri_str)
        if cached_entry:
            cached_path, expected_sz = cached_entry
            try:
                if os.path.isfile(cached_path):
                    actual_sz = os.path.getsize(cached_path)
                    if actual_sz > 0 and (expected_sz <= 0 or actual_sz == expected_sz):
                        return cached_path
            except OSError:
                pass
            with self._saf_materialize_guard:
                self._materialized_uri_cache.pop(doc_uri_str, None)

        settings = self.get_settings().get("settings", {})
        tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        match = None
        if tree_uri:
            saf_entries = self._list_saf_files_cached(tree_uri, force_refresh=False)
            match = next((e for e in saf_entries if e.get("uri") == doc_uri_str), None)
            if not match:
                saf_entries = self._list_saf_files_cached(tree_uri, force_refresh=True)
                match = next((e for e in saf_entries if e.get("uri") == doc_uri_str), None)
        if not match and doc_uri_str.startswith("content://media/"):
            public_sub = str(settings.get("public_subfolder") or "BeatVault")
            ms_entries = self._query_owned_mediastore_audio(public_sub)
            match = next((e for e in ms_entries if e.get("uri") == doc_uri_str), None)
        if not match:
            fallback_meta = ffmpeg_bridge.resolve_content_uri_meta(doc_uri_str)
            if isinstance(fallback_meta, dict) and (
                fallback_meta.get("found") or fallback_meta.get("uri") or fallback_meta.get("name")
            ):
                match = {
                    "uri": doc_uri_str,
                    "name": str(fallback_meta.get("name") or ""),
                    "size_bytes": int(fallback_meta.get("size_bytes") or 0),
                    "last_modified_ms": int(fallback_meta.get("last_modified_ms") or 0),
                    "lrc_uri": str(fallback_meta.get("lrc_uri") or ""),
                }

        if not match:
            return None

        cache_path = self._find_saf_cache_path(match)
        cache_dir = os.path.dirname(cache_path)
        os.makedirs(cache_dir, exist_ok=True)
        expected_size = int(match.get("size_bytes") or 0)
        with self._saf_materialize_guard:
            path_lock = self._saf_materialize_locks.setdefault(cache_path, threading.Lock())

        newly_copied = False
        with path_lock:
            cur_size = 0
            if os.path.isfile(cache_path):
                try:
                    cur_size = os.path.getsize(cache_path)
                except OSError:
                    cur_size = 0
            needs_copy = cur_size <= 0 or (expected_size > 0 and cur_size != expected_size)
            if needs_copy:
                ext = os.path.splitext(cache_path)[1] or ".bin"
                fd, tmp_path = tempfile.mkstemp(prefix=".saf_", suffix=ext, dir=cache_dir)
                os.close(fd)
                try:
                    ok = ffmpeg_bridge.materialize_saf_file(doc_uri_str, tmp_path)
                    tmp_size = os.path.getsize(tmp_path) if ok and os.path.isfile(tmp_path) else 0
                    if not ok or tmp_size <= 0 or (expected_size > 0 and tmp_size != expected_size):
                        return None
                    os.replace(tmp_path, cache_path)
                    newly_copied = True
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
            try:
                final_size = expected_size if expected_size > 0 else os.path.getsize(cache_path)
            except OSError:
                final_size = 0
            with self._saf_materialize_guard:
                self._materialized_uri_cache[doc_uri_str] = (cache_path, final_size)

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
            cover = self.extract_embedded_cover_bytes(cache_path)
            if cover:
                self.save_cached_cover(doc_uri, cover[0], cover[1])

        return cache_path

    def _is_safe_local_audio_path(self, raw_path: Optional[str]) -> Optional[str]:
        if not raw_path or not isinstance(raw_path, str):
            return None
        real_target = os.path.realpath(raw_path.strip())
        if not os.path.isfile(real_target):
            return None
        allowed_exts = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".webm"}
        if os.path.splitext(real_target)[1].lower() not in allowed_exts:
            return None
        music_dir = os.path.realpath(self._default_music_dir)
        app_files = os.path.realpath(self._app_files_dir)
        tmp_dir = os.path.realpath(tempfile.gettempdir())
        allowed_roots = [music_dir, os.path.dirname(music_dir), app_files, tmp_dir, "/storage", "/sdcard", "/mnt"]
        for root in allowed_roots:
            try:
                if root and os.path.commonpath([root, real_target]) == root:
                    return real_target
            except ValueError:
                pass
        return None

    def get_lyrics(
        self,
        title: str = "",
        artist: str = "",
        duration_sec: Optional[Any] = None,
        file_path: Optional[str] = None,
        force_online: bool = False,
    ) -> Dict[str, Any]:
        if not title and not file_path:
            return {"success": False, "error": "Title is required"}
        try:
            safe_local = None
            if file_path:
                fp_str = str(file_path).strip()
                if fp_str.startswith("content://"):
                    safe_local = self.materialize_saf_uri(fp_str) or None
                else:
                    safe_local = self._is_safe_local_audio_path(fp_str)
            if force_online:
                lyrics = LyricsService.fetch_lyrics(
                    title or "",
                    artist or "",
                    duration_sec,
                    file_path=None,
                    force_online=True,
                )
                if not lyrics and safe_local:
                    lyrics = LyricsService.load_local_lyrics(safe_local)
            else:
                lyrics = LyricsService.fetch_lyrics(
                    title or "",
                    artist or "",
                    duration_sec,
                    file_path=safe_local,
                    force_online=False,
                )
            if lyrics:
                return {"success": True, "lyrics": lyrics}
            return {"success": False, "error": "No lyrics found"}
        except Exception as e:
            logger.error(f"Error fetching lyrics: {e}")
            return {"success": False, "error": str(e)}

    def save_lyrics_offset(
        self,
        file_path: str = "",
        offset_sec: float = 0.0,
        synced_text: str = "",
    ) -> Dict[str, Any]:
        """Permanently bakes synced lyrics offset calibration into embedded tags / MediaStore / SAF."""
        if not file_path or not isinstance(file_path, str):
            return {"success": False, "error": "Track file path is required to save sync"}
        try:
            save_lrc = bool(self.get_settings().get("settings", {}).get("save_lrc_file", True))
            raw_path = str(file_path).strip()
            if not raw_path.startswith("content://"):
                safe_path = self._is_safe_local_audio_path(raw_path)
                if not safe_path:
                    return {"success": False, "error": "Access denied outside mobile music library"}
                calibrated = LyricsService.save_lyrics_offset(
                    safe_path,
                    float(offset_sec or 0.0),
                    synced_text_override=str(synced_text or ""),
                    save_lrc_file=save_lrc,
                )
                if not calibrated:
                    return {"success": False, "error": "No synced lyrics available to save"}
                settings = self.get_settings().get("settings", {})
                tree_uri = str(settings.get("custom_tree_uri") or "").strip()
                public_sub = str(settings.get("public_subfolder") or "BeatVault")
                new_uri = ""
                if not tree_uri and settings.get("export_public_music"):
                    title_tag, artist_tag, album_tag = "", "", ""
                    try:
                        import mutagen
                        mf = mutagen.File(safe_path, easy=True)
                        if mf and mf.tags:
                            title_tag = str((mf.tags.get("title") or [""])[0] or "")
                            artist_tag = str((mf.tags.get("artist") or [""])[0] or "")
                            album_tag = str((mf.tags.get("album") or [""])[0] or "")
                    except Exception:
                        pass
                    exported_pub = ffmpeg_bridge.export_to_mediastore(
                        safe_path,
                        title=title_tag,
                        artist=artist_tag,
                        album=album_tag,
                        tree_uri="",
                        subfolder=public_sub,
                    )
                    if exported_pub:
                        new_uri = str(exported_pub)
                        if new_uri.startswith("content://media/"):
                            with self._meta_lock:
                                ms_map = self._load_json_cache("mediastore_uri_map.json")
                                ms_map[os.path.basename(safe_path)] = {"uri": new_uri, "subfolder": public_sub}
                                self._save_json_cache("mediastore_uri_map.json", ms_map)
                self._invalidate_storage_caches()
                out_local: Dict[str, Any] = {"success": True, "synced": calibrated}
                if new_uri and new_uri.startswith("content://"):
                    enc_pub = quote(new_uri, safe="")
                    out_local["new_file_path"] = new_uri
                    out_local["stream_url"] = f"/api/stream?path={enc_pub}"
                    out_local["cover_url"] = f"/api/cover?path={enc_pub}"
                return out_local

            cached_path = self.materialize_saf_uri(raw_path)
            if not cached_path or not os.path.isfile(cached_path):
                return {"success": False, "error": "Could not access local track for saving"}

            calibrated = LyricsService.save_lyrics_offset(
                cached_path,
                float(offset_sec or 0.0),
                synced_text_override=str(synced_text or ""),
                save_lrc_file=save_lrc or os.path.isfile(f"{os.path.splitext(cached_path)[0]}.lrc"),
            )
            if not calibrated:
                return {"success": False, "error": "No synced lyrics available to save"}

            settings = self.get_settings().get("settings", {})
            tree_uri = str(settings.get("custom_tree_uri") or "").strip()
            public_sub = str(settings.get("public_subfolder") or "BeatVault")
            uri_meta = ffmpeg_bridge.resolve_content_uri_meta(raw_path) or {}
            orig_name = str(uri_meta.get("name") or "").strip()
            if not orig_name and tree_uri:
                for ent in self._list_saf_files_cached(tree_uri, force_refresh=False):
                    if ent.get("uri") == raw_path and ent.get("name"):
                        orig_name = str(ent["name"]).strip()
                        break
            if not orig_name and raw_path.startswith("content://media/"):
                for ent in self._query_owned_mediastore_audio(public_sub):
                    if ent.get("uri") == raw_path and ent.get("name"):
                        orig_name = str(ent["name"]).strip()
                        break
            if not orig_name:
                orig_name = os.path.basename(cached_path)

            title_tag = ""
            artist_tag = ""
            album_tag = ""
            try:
                import mutagen
                mf = mutagen.File(cached_path, easy=True)
                if mf and mf.tags:
                    title_tag = str((mf.tags.get("title") or [""])[0] or "")
                    artist_tag = str((mf.tags.get("artist") or [""])[0] or "")
                    album_tag = str((mf.tags.get("album") or [""])[0] or "")
            except Exception:
                pass

            stage_dir = tempfile.mkdtemp(prefix="bv_lrc_save_")
            new_uri = ""
            try:
                staged_audio = os.path.join(stage_dir, orig_name)
                shutil.copy2(cached_path, staged_audio)
                cached_lrc = f"{os.path.splitext(cached_path)[0]}.lrc"
                staged_lrc = f"{os.path.splitext(staged_audio)[0]}.lrc"
                if save_lrc and os.path.isfile(cached_lrc):
                    shutil.copy2(cached_lrc, staged_lrc)

                target_tree = tree_uri if tree_uri else ""
                needs_export = bool(target_tree or settings.get("export_public_music") or raw_path.startswith("content://media/"))
                if needs_export:
                    exported = ffmpeg_bridge.export_to_mediastore(
                        staged_audio,
                        title=title_tag,
                        artist=artist_tag,
                        album=album_tag,
                        tree_uri=target_tree,
                        subfolder=public_sub,
                    )
                    if not exported:
                        return {"success": False, "error": "Failed to export calibrated audio to phone storage"}
                    new_uri = str(exported)
                    if save_lrc and target_tree and os.path.isfile(staged_lrc):
                        ffmpeg_bridge.export_companion_to_tree(
                            staged_lrc, target_tree, "application/octet-stream"
                        )
                    try:
                        new_size = os.path.getsize(cached_path)
                    except OSError:
                        new_size = 0
                    with self._saf_materialize_guard:
                        self._materialized_uri_cache.pop(raw_path, None)
                        self._materialized_uri_cache[new_uri] = (cached_path, new_size)
                    if new_uri != raw_path:
                        with self._meta_lock:
                            meta_map = self._load_json_cache("saf_meta_cache.json")
                            prev_meta = meta_map.pop(raw_path, None)
                            if isinstance(prev_meta, dict):
                                prev_meta["uri"] = new_uri
                                prev_meta["has_lrc"] = True
                                meta_map[new_uri] = prev_meta
                                self._save_json_cache("saf_meta_cache.json", meta_map)
                            if new_uri.startswith("content://media/"):
                                ms_map = self._load_json_cache("mediastore_uri_map.json")
                                ms_map[orig_name] = {"uri": new_uri, "subfolder": public_sub}
                                self._save_json_cache("mediastore_uri_map.json", ms_map)
                        old_cov = self.get_cached_cover(raw_path)
                        if old_cov:
                            self.save_cached_cover(new_uri, old_cov[0], old_cov[1])
                            self._delete_cached_cover(raw_path)
                    self._invalidate_storage_caches()
                    if target_tree:
                        self._list_saf_files_cached(target_tree, force_refresh=True)
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

            out: Dict[str, Any] = {"success": True, "synced": calibrated}
            if new_uri and new_uri != raw_path:
                enc_new = quote(new_uri, safe="")
                out["new_file_path"] = new_uri
                out["stream_url"] = f"/api/stream?path={enc_new}"
                out["cover_url"] = f"/api/cover?path={enc_new}"
            return out
        except Exception as e:
            logger.error(f"Error saving lyrics offset: {e}")
            return {"success": False, "error": str(e)}

    def _get_temp_cache_paths(self) -> List[str]:
        paths: List[str] = []
        tmp_root = tempfile.gettempdir()
        for pattern in ("beatvault_dl_*", "spot_dl_*", "beatvault_cache_*", "share_tmp", "saf_cache", "updates"):
            paths.extend(glob.glob(os.path.join(tmp_root, pattern)))
        app_cache = os.path.join(self._app_files_dir, "cache")
        if os.path.isdir(app_cache):
            # Preserve persistent metadata & thumbnail caches (saf_meta_cache.json, id3_meta_cache.json,
            # mediastore_uri_map.json, cover_cache) when clearing temporary engine cache.
            for name in ("saf_cache", "share_tmp", "updates"):
                candidate = os.path.join(app_cache, name)
                if os.path.exists(candidate):
                    paths.append(candidate)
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
        genre = ""
        release_year = 0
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
                    if tags.get("TCON"):
                        genre = str(tags["TCON"].text[0]).strip()
                    raw_dt = ""
                    if tags.get("TDRC") and getattr(tags["TDRC"], "text", None):
                        raw_dt = str(tags["TDRC"].text[0])
                    elif tags.get("TYER") and getattr(tags["TYER"], "text", None):
                        raw_dt = str(tags["TYER"].text[0])
                    if raw_dt:
                        ym = re.search(r"\b(19\d{2}|20\d{2})\b", raw_dt)
                        if ym:
                            release_year = int(ym.group(1))
                    if not has_lrc:
                        has_txxx = any(
                            (getattr(f, "desc", "") or "").strip().upper() in ("SYNCEDLYRICS", "LYRICS")
                            and any(str(x).strip() for x in (getattr(f, "text", None) or []))
                            for f in tags.getall("TXXX")
                        )
                        if tags.getall("SYLT") or tags.getall("USLT") or has_txxx:
                            has_lrc = True
                elif ext == ".m4a" and mf is not None and getattr(mf, "tags", None):
                    t = mf.tags
                    if t.get("\xa9nam"):
                        title = str(t["\xa9nam"][0])
                    if t.get("\xa9ART"):
                        artist = str(t["\xa9ART"][0])
                    if t.get("\xa9alb"):
                        album = str(t["\xa9alb"][0])
                    if t.get("\xa9gen"):
                        genre = str(t["\xa9gen"][0]).strip()
                    if t.get("\xa9day"):
                        ym = re.search(r"\b(19\d{2}|20\d{2})\b", str(t["\xa9day"][0]))
                        if ym:
                            release_year = int(ym.group(1))
                    if not has_lrc and t.get("\xa9lyr"):
                        has_lrc = any(str(x).strip() for x in (t.get("\xa9lyr") or []))
                elif mf is not None and getattr(mf, "tags", None):
                    t = mf.tags
                    if t.get("title"):
                        title = str(t["title"][0])
                    if t.get("artist"):
                        artist = str(t["artist"][0])
                    if t.get("album"):
                        album = str(t["album"][0])
                    if t.get("genre"):
                        genre = str(t["genre"][0]).strip()
                    raw_dt = str((t.get("date") or t.get("year") or [""])[0] or "")
                    if raw_dt:
                        ym = re.search(r"\b(19\d{2}|20\d{2})\b", raw_dt)
                        if ym:
                            release_year = int(ym.group(1))
                    if not has_lrc and (t.get("SYNCEDLYRICS") or t.get("LYRICS") or t.get("syncedlyrics") or t.get("lyrics")):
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
            "genre": genre,
            "year": release_year,
            "duration": dur_fmt,
            "duration_sec": duration_sec,
            "quality": quality_label,
            "bitrate": bitrate_kbps,
            "isFlac": is_flac,
            "has_lrc": has_lrc,
        }

    def _scan_saf_tracks(self, custom_tree_uri: str) -> Tuple[List[Dict[str, Any]], int, int, int]:
        tracks: List[Dict[str, Any]] = []
        flac_bytes = 0
        mp3_bytes = 0
        flac_count = 0

        with self._meta_lock:
            saf_meta_map = self._load_json_cache("saf_meta_cache.json")
        saf_entries = sorted(
            self._list_saf_files_cached(custom_tree_uri, force_refresh=True),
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
            tracks.append({
                "id": f"saf-{hashlib.md5(uri.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                "title": meta["title"],
                "artist": meta["artist"],
                "album": meta["album"],
                "genre": meta.get("genre", ""),
                "year": int(meta.get("year") or 0),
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
                "cover_url": f"/api/cover?path={encoded_uri}&title={quote(str(meta.get('title') or ''), safe='')}&artist={quote(str(meta.get('artist') or ''), safe='')}",
                "isFlac": meta["isFlac"],
                "has_lrc": meta["has_lrc"],
                "addedAt": int(entry.get("last_modified_ms") or 0),
            })
        return tracks, flac_bytes, mp3_bytes, flac_count

    def get_library_tracks(self, folder_path: str = "") -> Dict[str, Any]:
        settings = self.get_settings().get("settings", {})
        folder = self._resolve_safe_folder(folder_path or settings.get("destination_folder"))
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        export_public_music = bool(settings.get("export_public_music", True))
        public_subfolder = str(settings.get("public_subfolder") or "BeatVault")
        destination_display = str(
            settings.get("destination_display")
            or (f"Music/{public_subfolder}" if export_public_music else "Private App Vault")
        )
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

        try:
            if custom_tree_uri:
                # SAF mode: isolate Library & storage stats to user-selected SAF folder only
                tracks, flac_bytes, mp3_bytes, flac_count = self._scan_saf_tracks(custom_tree_uri)
            else:
                seen_names = set()
                by_name_idx: Dict[str, int] = {}

                if folder and os.path.isdir(folder):
                    entries = []
                    for e in os.scandir(folder):
                        try:
                            if e.is_file() and os.path.splitext(e.name)[1].lower() in audio_exts:
                                entries.append((e, e.stat()))
                        except OSError:
                            continue
                    entries.sort(key=lambda pair: pair[1].st_mtime, reverse=True)
                    for entry, stat in entries:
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
                        lower_name = entry.name.lower()
                        seen_names.add(lower_name)
                        by_name_idx[lower_name] = len(tracks)
                        tracks.append({
                            "id": f"disk-{hashlib.md5(entry.path.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                            "title": meta["title"],
                            "artist": meta["artist"],
                            "album": meta["album"],
                            "genre": meta.get("genre", ""),
                            "year": int(meta.get("year") or 0),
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
                            "cover_url": f"/api/cover?path={encoded_path}&title={quote(str(meta.get('title') or ''), safe='')}&artist={quote(str(meta.get('artist') or ''), safe='')}",
                            "isFlac": meta["isFlac"],
                            "has_lrc": meta["has_lrc"],
                            "addedAt": int(stat.st_mtime * 1000),
                        })

                if export_public_music:
                    ms_entries = self._query_owned_mediastore_audio(public_subfolder)
                    if ms_entries:
                        with self._meta_lock:
                            ms_map = self._load_json_cache("mediastore_uri_map.json")
                            saf_meta_map = self._load_json_cache("saf_meta_cache.json")
                        ms_map_dirty = False
                        for ms_item in ms_entries:
                            name = str(ms_item.get("name") or "").strip()
                            ms_uri = str(ms_item.get("uri") or "").strip()
                            if not name or not ms_uri:
                                continue
                            lower_name = name.lower()
                            if name not in ms_map or ms_map.get(name, {}).get("uri") != ms_uri:
                                ms_map[name] = {"uri": ms_uri, "subfolder": public_subfolder}
                                ms_map_dirty = True

                            if lower_name in seen_names:
                                idx = by_name_idx[lower_name]
                                tracks[idx]["mediastore_uri"] = ms_uri
                                continue

                            size_bytes = int(ms_item.get("size_bytes") or 0)
                            size_mb = round(size_bytes / (1024 * 1024), 2)
                            cache_candidate = self._find_saf_cache_path(ms_item)
                            cached_meta = saf_meta_map.get(ms_uri) if isinstance(saf_meta_map.get(ms_uri), dict) else None
                            local_ms_path = str(ms_item.get("path") or "").strip()
                            if local_ms_path and os.path.isfile(local_ms_path):
                                meta = self._inspect_local_audio_metadata(local_ms_path, name)
                            elif os.path.isfile(cache_candidate):
                                meta = self._inspect_local_audio_metadata(cache_candidate, name)
                            elif cached_meta:
                                meta = dict(cached_meta)
                            else:
                                meta = self._inspect_local_audio_metadata("", name)
                                ms_title = str(ms_item.get("title") or "").strip()
                                ms_artist = str(ms_item.get("artist") or "").strip()
                                ms_album = str(ms_item.get("album") or "").strip()
                                ms_genre = str(ms_item.get("genre") or "").strip()
                                ms_dur_ms = int(ms_item.get("duration_ms") or 0)
                                if ms_title:
                                    meta["title"] = ms_title
                                if ms_artist and ms_artist != "<unknown>":
                                    meta["artist"] = ms_artist
                                if ms_album and ms_album != "<unknown>":
                                    meta["album"] = ms_album
                                if ms_genre and ms_genre != "<unknown>":
                                    meta["genre"] = ms_genre
                                if ms_dur_ms > 0:
                                    dur_sec = int(round(ms_dur_ms / 1000.0))
                                    meta["duration_sec"] = dur_sec
                                    meta["duration"] = f"{dur_sec // 60}:{dur_sec % 60:02d}"

                            if meta["isFlac"]:
                                flac_bytes += size_bytes
                                flac_count += 1
                            else:
                                mp3_bytes += size_bytes

                            encoded_uri = quote(ms_uri, safe="")
                            seen_names.add(lower_name)
                            tracks.append({
                                "id": f"ms-{hashlib.md5(ms_uri.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                                "title": meta["title"],
                                "artist": meta["artist"],
                                "album": meta["album"],
                                "genre": meta.get("genre", ""),
                                "year": int(meta.get("year") or 0),
                                "duration": meta["duration"],
                                "duration_sec": meta["duration_sec"],
                                "quality": meta["quality"],
                                "bitrate": meta["bitrate"],
                                "size_bytes": size_bytes,
                                "size": size_mb,
                                "file_path": ms_uri,
                                "destination_file": ms_uri,
                                "mediastore_uri": ms_uri,
                                "is_saf": False,
                                "stream_url": f"/api/stream?path={encoded_uri}",
                                "cover_url": f"/api/cover?path={encoded_uri}&title={quote(str(meta.get('title') or ''), safe='')}&artist={quote(str(meta.get('artist') or ''), safe='')}",
                                "isFlac": meta["isFlac"],
                                "has_lrc": meta["has_lrc"],
                                "addedAt": int(ms_item.get("last_modified_ms") or 0),
                            })
                        if ms_map_dirty:
                            with self._meta_lock:
                                self._save_json_cache("mediastore_uri_map.json", ms_map)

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
            if file_path.startswith("content://media/"):
                subfolder = str(settings.get("public_subfolder") or "BeatVault")
                ms_entries = self._query_owned_mediastore_audio(subfolder)
                match = next((e for e in ms_entries if e.get("uri") == file_path), None)
                fname = str((match or {}).get("name") or "")
                with self._meta_lock:
                    ms_map = self._load_json_cache("mediastore_uri_map.json")
                    if not fname:
                        for k, v in list(ms_map.items()):
                            if isinstance(v, dict) and v.get("uri") == file_path:
                                fname = k
                                subfolder = str(v.get("subfolder") or subfolder)
                                break
                    if not match and not fname:
                        return {"success": False, "error": "Track not found in MediaStore"}
                    if fname and fname in ms_map:
                        del ms_map[fname]
                        self._save_json_cache("mediastore_uri_map.json", ms_map)
                    meta_map = self._load_json_cache("saf_meta_cache.json")
                    if file_path in meta_map:
                        del meta_map[file_path]
                        self._save_json_cache("saf_meta_cache.json", meta_map)
                ffmpeg_bridge.delete_mediastore_track(fname, subfolder, file_path)
                if match:
                    cached = self._find_saf_cache_path(match)
                    if os.path.isfile(cached):
                        try:
                            os.remove(cached)
                        except OSError:
                            pass
                self._delete_cached_cover(file_path)
                self._invalidate_storage_caches()
                return {"success": True}

            if not tree_uri:
                return {"success": False, "error": "No custom folder configured"}
            saf_entries = self._list_saf_files_cached(tree_uri, force_refresh=True)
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
            self._delete_cached_cover(file_path)
            self._invalidate_storage_caches()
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
            # Delete matching public MediaStore copy only when operating in Public Music mode
            export_pub = bool(settings.get("export_public_music", True)) and not str(settings.get("custom_tree_uri") or "").strip()
            subfolder = str(settings.get("public_subfolder") or "BeatVault")
            stored_uri = ""
            with self._meta_lock:
                if export_pub:
                    ms_map = self._load_json_cache("mediastore_uri_map.json")
                    entry = ms_map.pop(fname, None)
                    if isinstance(entry, dict):
                        stored_uri = str(entry.get("uri") or "")
                        subfolder = str(entry.get("subfolder") or subfolder)
                        self._save_json_cache("mediastore_uri_map.json", ms_map)
                id3_map = self._load_json_cache("id3_meta_cache.json")
                if id3_map:
                    removed_id3 = False
                    for key_cand in (file_path, abs_target):
                        if key_cand in id3_map:
                            del id3_map[key_cand]
                            removed_id3 = True
                    if removed_id3:
                        self._save_json_cache("id3_meta_cache.json", id3_map)
            if export_pub:
                ffmpeg_bridge.delete_mediastore_track(fname, subfolder, stored_uri)
            self._delete_cached_cover(abs_target)
            if stored_uri:
                self._delete_cached_cover(stored_uri)
            self._invalidate_storage_caches()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_storage_stats(self, folder_path: str = "") -> Dict[str, Any]:
        """Fast storage breakdown & free-space check without full cover/ID3 parsing."""
        settings = self.get_settings().get("settings", {})
        folder = self._resolve_safe_folder(folder_path or settings.get("destination_folder"))
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        export_public_music = bool(settings.get("export_public_music", True))
        public_subfolder = str(settings.get("public_subfolder") or "BeatVault")
        cache_bytes = sum(self._measure_path_bytes(p) for p in self._get_temp_cache_paths())

        free_bytes = 0
        try:
            check_target = folder if os.path.exists(folder) else self._app_files_dir
            free_bytes = shutil.disk_usage(check_target).free
        except Exception:
            pass

        audio_exts = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
        mp3_bytes = 0
        flac_bytes = 0
        flac_count = 0
        total_tracks = 0
        try:
            if custom_tree_uri:
                saf_entries = self._list_saf_files_cached(custom_tree_uri, force_refresh=False)
                for e in saf_entries:
                    name = str(e.get("name") or "").lower()
                    ext = os.path.splitext(name)[1]
                    if ext not in audio_exts:
                        continue
                    total_tracks += 1
                    sz = int(e.get("size_bytes") or 0)
                    if ext == ".flac":
                        flac_bytes += sz
                        flac_count += 1
                    else:
                        mp3_bytes += sz
            else:
                seen_names = set()
                if folder and os.path.isdir(folder):
                    for entry in os.scandir(folder):
                        if not entry.is_file():
                            continue
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext not in audio_exts:
                            continue
                        seen_names.add(entry.name.lower())
                        total_tracks += 1
                        sz = entry.stat().st_size
                        if ext == ".flac":
                            flac_bytes += sz
                            flac_count += 1
                        else:
                            mp3_bytes += sz
                if export_public_music:
                    for ms_item in self._query_owned_mediastore_audio(public_subfolder):
                        name = str(ms_item.get("name") or "").strip()
                        if not name or name.lower() in seen_names:
                            continue
                        ext = os.path.splitext(name)[1].lower()
                        if ext not in audio_exts:
                            continue
                        seen_names.add(name.lower())
                        total_tracks += 1
                        sz = int(ms_item.get("size_bytes") or 0)
                        if ext == ".flac":
                            flac_bytes += sz
                            flac_count += 1
                        else:
                            mp3_bytes += sz
        except Exception as e:
            logger.debug(f"Quick storage stats partial read: {e}")

        return {
            "success": True,
            "stats": {
                "total_tracks": total_tracks,
                "total_bytes": flac_bytes + mp3_bytes,
                "flac_bytes": flac_bytes,
                "mp3_bytes": mp3_bytes,
                "cache_bytes": cache_bytes,
                "free_bytes": free_bytes,
                "flac_count": flac_count,
            },
        }

    def clear_cache(self) -> Dict[str, Any]:
        with self._download_lock:
            is_running = (
                (self.current_worker and self.current_worker.stats.get("is_active"))
                or (self._worker_thread is not None and self._worker_thread.is_alive())
            )
            if is_running:
                return {"success": False, "error": "Finish or cancel active downloads before clearing temporary cache."}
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
            with self._meta_lock:
                self._playlist_cache.clear()
            with self._detector_cache_lock:
                self._cached_detector = None
                self._cached_saf_sig = None
            try:
                self._stream_resolver.clear_cache()
            except Exception:
                pass
        return {
            "success": True,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        }

    def _get_enriched_saf_entries(self, custom_tree_uri: str, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if not custom_tree_uri:
            return []
        saf_entries = self._list_saf_files_cached(custom_tree_uri, force_refresh=force_refresh)
        if not saf_entries:
            return []
        with self._meta_lock:
            saf_meta_map = self._load_json_cache("saf_meta_cache.json")
        enriched_saf = []
        for entry in saf_entries:
            uri = str(entry.get("uri") or "")
            meta = saf_meta_map.get(uri) if uri else None
            if isinstance(meta, dict) and (meta.get("title") or meta.get("artist")):
                merged = dict(entry)
                if meta.get("title"):
                    merged["title"] = meta["title"]
                if meta.get("artist"):
                    merged["artist"] = meta["artist"]
                enriched_saf.append(merged)
            else:
                enriched_saf.append(entry)
        return enriched_saf

    def _get_enriched_vault_entries(
        self,
        settings: Dict[str, Any],
        target_dir: str,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        if custom_tree_uri:
            return self._get_enriched_saf_entries(custom_tree_uri, force_refresh=force_refresh)
        if not bool(settings.get("export_public_music", True)):
            return []

        public_subfolder = str(settings.get("public_subfolder") or "BeatVault").strip() or "BeatVault"
        ms_entries = self._query_owned_mediastore_audio(public_subfolder)
        if not ms_entries:
            return []

        seen_local: set = set()
        if target_dir and os.path.isdir(target_dir):
            try:
                for entry in os.scandir(target_dir):
                    if entry.is_file():
                        seen_local.add(entry.name.lower())
            except Exception:
                pass

        with self._meta_lock:
            saf_meta_map = self._load_json_cache("saf_meta_cache.json")

        enriched_ms: List[Dict[str, Any]] = []
        for ms_item in ms_entries:
            name = str(ms_item.get("name") or "").strip()
            uri = str(ms_item.get("uri") or "").strip()
            if not name or not uri or name.lower() in seen_local:
                continue
            merged = dict(ms_item)
            meta = saf_meta_map.get(uri)
            if isinstance(meta, dict) and (meta.get("title") or meta.get("artist")):
                if meta.get("title"):
                    merged["title"] = meta["title"]
                if meta.get("artist"):
                    merged["artist"] = meta["artist"]
            else:
                ms_art = str(merged.get("artist") or "").strip()
                if ms_art == "<unknown>":
                    merged["artist"] = ""
            enriched_ms.append(merged)
        return enriched_ms

    def scan_duplicates(self, tracks: List[Dict[str, Any]], folder: str = "") -> Dict[str, Any]:
        if not isinstance(tracks, list):
            return {"success": False, "error": "Tracks must be a list"}
        settings = self.get_settings().get("settings", {})
        target_dir = self._resolve_safe_folder(folder or settings.get("destination_folder"))
        os.makedirs(target_dir, exist_ok=True)
        vault_entries = self._get_enriched_vault_entries(settings, target_dir, force_refresh=False)

        saf_sig = tuple(
            (
                str(e.get("uri") or ""),
                int(e.get("size_bytes") or 0),
                int(e.get("last_modified_ms") or 0),
                str(e.get("title") or ""),
                str(e.get("artist") or ""),
            )
            for e in vault_entries
        )
        id3_cache_path = os.path.join(self._app_files_dir, "cache", "id3_meta_cache.json")

        try:
            with self._detector_cache_lock:
                detector = self._cached_detector
                if detector is None or detector.target_directory != target_dir:
                    detector = DuplicateDetector(
                        target_dir,
                        extra_entries=vault_entries,
                        meta_cache_path=id3_cache_path,
                    )
                    self._cached_detector = detector
                    self._cached_saf_sig = saf_sig
                elif self._cached_saf_sig != saf_sig:
                    detector.refresh_cache(extra_entries=vault_entries)
                    self._cached_saf_sig = saf_sig

                dups = detector.check_duplicates_batch(tracks)

            duplicate_count = 0
            results = []
            for track, dup in zip(tracks, dups):
                if not isinstance(track, dict):
                    continue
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
        auto_skip_duplicates: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._download_lock:
            if self.current_worker and (
                self.current_worker.stats.get("is_active")
                or (self._worker_thread is not None and self._worker_thread.is_alive())
            ):
                if (self._worker_thread and not self._worker_thread.is_alive()) or self.current_worker.stats.get("is_cancelled"):
                    if self._worker_thread and self._worker_thread.is_alive():
                        self._worker_thread.join(timeout=2.0)
                    if self._worker_thread and self._worker_thread.is_alive():
                        return {"success": False, "error": "Previous download is still finishing cleanup; please wait."}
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
            resolved_auto_skip = (
                bool(settings.get("auto_skip_duplicates", True))
                if auto_skip_duplicates is None
                else bool(auto_skip_duplicates)
            )
            export_pub = bool(settings.get("export_public_music", True))
            custom_tree_uri = str(settings.get("custom_tree_uri") or "").strip()
            public_subfolder = str(settings.get("public_subfolder") or "BeatVault").strip() or "BeatVault"
            saf_entries = self._get_enriched_vault_entries(settings, target_folder, force_refresh=False)

            # Clear stale events from previous sessions while preserving monotonic sequence numbering
            with self._event_lock:
                self._events.clear()
                start_seq = self._event_seq
                self._download_session_id += 1
                session_id = self._download_session_id

            def on_progress(payload):
                if session_id != self._download_session_id:
                    return
                self._emit_event("download_progress", payload)

            def on_track_complete(payload):
                if session_id != self._download_session_id:
                    return
                tr = payload.get("track") if isinstance(payload, dict) else None
                if isinstance(tr, dict):
                    replaced_saf = str(tr.pop("_replaced_saf_uri", "") or "")
                    replaced_local = str(tr.pop("_replaced_local_file", "") or "")
                    if replaced_saf:
                        with self._meta_lock:
                            meta_map = self._load_json_cache("saf_meta_cache.json")
                            if replaced_saf in meta_map:
                                del meta_map[replaced_saf]
                                self._save_json_cache("saf_meta_cache.json", meta_map)
                        self._delete_cached_cover(replaced_saf)
                    if replaced_local:
                        old_fname = os.path.basename(replaced_local)
                        with self._meta_lock:
                            ms_map = self._load_json_cache("mediastore_uri_map.json")
                            ms_dirty = False
                            for mk in [
                                k for k, v in ms_map.items()
                                if k == old_fname or (isinstance(v, dict) and v.get("uri") == replaced_local)
                            ]:
                                ms_map.pop(mk, None)
                                ms_dirty = True
                            if ms_dirty:
                                self._save_json_cache("mediastore_uri_map.json", ms_map)
                            id3_map = self._load_json_cache("id3_meta_cache.json")
                            id3_dirty = False
                            for k_cand in (replaced_local, os.path.abspath(replaced_local)):
                                if k_cand in id3_map:
                                    id3_map.pop(k_cand, None)
                                    id3_dirty = True
                            if id3_dirty:
                                self._save_json_cache("id3_meta_cache.json", id3_map)
                        self._delete_cached_cover(replaced_local)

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
                    self._invalidate_storage_caches()
                self._emit_event("track_complete", payload)

            def on_duplicate_detected(track, dup_info):
                if session_id != self._download_session_id:
                    return
                self._emit_event("duplicate_detected", {"track": track, "duplicate_info": dup_info})

            def on_finished(stats):
                if session_id != self._download_session_id:
                    return
                self._invalidate_storage_caches()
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
                auto_skip_duplicates=resolved_auto_skip,
                wifi_only=bool(settings.get("wifi_only", False)),
                connectivity_check_fn=ffmpeg_bridge.get_network_state,
                on_cover_ready=self.save_cached_cover,
                meta_cache_path=os.path.join(self._app_files_dir, "cache", "id3_meta_cache.json"),
            )

            self._worker_thread = threading.Thread(target=self.current_worker.run, daemon=True)
            self._worker_thread.start()
            return {
                "success": True,
                "message": "Download started",
                "destination_folder": target_folder,
                "latest_event_seq": start_seq,
            }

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
        with self._event_lock:
            latest_seq = self._event_seq
        if self.current_worker:
            snap = self.current_worker.get_stats_snapshot()
            return {
                "success": True,
                "stats": snap,
                "queue": snap.get("queue", []),
                "latest_event_seq": latest_seq,
            }
        return {"success": False, "message": "Idle", "latest_event_seq": latest_seq}

    def get_version_info(self) -> Dict[str, Any]:
        return {"success": True, "info": get_version_info()}

    def get_online_stream_url(
        self,
        title: str = "",
        artist: str = "",
        track_id: str = "",
        url: str = "",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Resolves a direct progressive audio stream URL on demand and exposes an in-process proxy path."""
        try:
            res = self._stream_resolver.resolve(
                title=title,
                artist=artist,
                track_id=track_id,
                url=url,
                force_refresh=bool(force_refresh),
            )
            if res.get("success") and res.get("stream_key"):
                cdn_url = str(res.get("stream_url") or "")
                res = dict(res)
                if cdn_url.startswith(("http://", "https://")):
                    res["cdn_url"] = cdn_url
                res["stream_url"] = f"/api/online_stream?key={res['stream_key']}"
            return res
        except Exception as e:
            logger.error(f"Online stream resolution error: {e}")
            return {"success": False, "error": str(e)}

    # =========================================================================
    # Online Discovery, Recommendations & Persistent User Playlists
    # =========================================================================
    def _get_playlist_store(self) -> UserPlaylistStore:
        path = os.path.join(self._app_files_dir, "playlists.json")
        with self._playlist_store_lock:
            if self._playlist_store is None or self._playlist_store_path != path:
                self._playlist_store = UserPlaylistStore(path)
                self._playlist_store_path = path
            return self._playlist_store

    def discover_music(
        self,
        query: str = "",
        category: str = "trending",
        limit: int = 24,
        region: str = "us",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Discovers regional trending charts or online search results."""
        try:
            return self._discover_service.discover_music(
                query=query,
                category=category,
                limit=limit,
                region=region,
                force_refresh=bool(force_refresh),
            )
        except Exception as e:
            logger.error(f"Android discovery failed: {e}")
            return {"success": False, "error": str(e)}

    def get_recommendations(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Generates personalized recommendations from listening and library signals."""
        try:
            return self._discover_service.get_recommendations(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                variation=variation,
                avoid_artists=avoid_artists,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Android recommendations failed: {e}")
            return {"success": False, "error": str(e)}

    def get_daily_mixes(
        self,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit_per_mix: int = 50,
        region: str = "us",
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Generates 3 distinct artist/vibe-clustered Daily Mixes."""
        try:
            return self._discover_service.get_daily_mixes(
                artist_profiles=artist_profiles,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                limit_per_mix=limit_per_mix,
                region=region,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Android daily mixes failed: {e}")
            return {"success": False, "error": str(e)}

    def get_fresh_radar(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        played_keys: Optional[List[str]] = None,
        vault_keys: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit: int = 45,
        region: str = "us",
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Generates zero-repeat Fresh For You radar plus 'Because You Listened To [Artist]'."""
        try:
            return self._discover_service.get_fresh_radar(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                played_keys=played_keys,
                vault_keys=vault_keys,
                avoid_artists=avoid_artists,
                limit=limit,
                region=region,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Android fresh radar failed: {e}")
            return {"success": False, "error": str(e)}

    def get_mood_mix(
        self,
        mood_key: str = "chill",
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Generates a mood-aligned mix for Mood Capsules."""
        try:
            return self._discover_service.get_mood_mix(
                mood_key=mood_key,
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                limit=limit,
                region=region,
                variation=variation,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Android mood mix failed: {e}")
            return {"success": False, "error": str(e)}

    def get_artist_hub(
        self,
        artist_name: str = "",
        region: str = "us",
        avoid_artists: Optional[List[str]] = None,
        limit: int = 18,
    ) -> Dict[str, Any]:
        """Fetches Artist Hub songs, albums & similar artists."""
        try:
            return self._discover_service.get_artist_hub(
                artist_name=artist_name,
                region=region,
                avoid_artists=avoid_artists,
                limit=limit,
            )
        except Exception as e:
            logger.error(f"Android artist hub failed: {e}")
            return {"success": False, "error": str(e)}

    def get_home_playlists(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        region: str = "us",
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds Home Favorite Artists, Artist Mix playlists ('This Is X'), and Charts/Throwback playlists."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.get_home_playlists(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                avoid_artists=avoid_artists,
                region=region,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Android home playlists failed: {e}")
            return {"success": False, "error": str(e), "favorite_artists": [], "artist_mixes": [], "charts_playlists": []}

    def search_lyrics(
        self,
        query: str = "",
        limit: int = 16,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Searches songs by lyric snippet across offline Vault & online LRCLIB."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return LyricsService.search_lyrics(query=query, local_tracks=tracks_pool, limit=limit)
        except Exception as e:
            logger.error(f"Android lyrics search failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def get_time_of_day_mix(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        hour: Optional[int] = None,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds a time-of-day Morning, Afternoon, Evening, or Late-Night mix."""
        try:
            return self._discover_service.get_time_of_day_mix(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                variation=variation,
                hour=hour,
                avoid_artists=avoid_artists,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Android time-of-day mix failed: {e}")
            return {"success": False, "error": str(e)}

    def get_song_radio(
        self,
        seed_title: str = "",
        seed_artist: str = "",
        seed_genre: str = "",
        exclude_titles: Optional[List[str]] = None,
        limit: int = 45,
        region: str = "us",
        mode: str = "song",
        avoid_artists: Optional[List[str]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Generates a continuous Song or Artist Radio queue seeded from a track."""
        try:
            return self._discover_service.get_song_radio(
                seed_title=seed_title,
                seed_artist=seed_artist,
                seed_genre=seed_genre,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                mode=mode,
                avoid_artists=avoid_artists,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Android song radio failed: {e}")
            return {"success": False, "error": str(e)}

    def generate_smart_playlist(
        self,
        prompt: str = "",
        vibe_key: str = "",
        mix_mode: str = "balanced",
        limit: int = 35,
        region: str = "us",
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Generates a smart cohesive playlist blending offline Vault tracks and online discovery."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.generate_smart_playlist(
                prompt=prompt,
                vibe_key=vibe_key,
                mix_mode=mix_mode,
                limit=limit,
                region=region,
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                artist_profiles=artist_profiles,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Android smart playlist generation failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def suggest_playlist_additions(
        self,
        playlist_tracks: Optional[List[Dict[str, Any]]] = None,
        playlist_name: str = "",
        limit: int = 12,
        region: str = "us",
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Suggests companion tracks matching a playlist's centroid for 1-click Enhance."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.suggest_playlist_additions(
                playlist_tracks=playlist_tracks,
                playlist_name=playlist_name,
                limit=limit,
                region=region,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Android playlist enhance suggestions failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def get_user_playlists(self) -> Dict[str, Any]:
        """Loads custom user playlists from persistent Android app storage."""
        try:
            playlists = self._get_playlist_store().load()
            return {"success": True, "playlists": playlists, "count": len(playlists)}
        except Exception as e:
            logger.error(f"Failed to load mobile playlists: {e}")
            return {"success": False, "playlists": [], "error": str(e)}

    def save_user_playlists(self, playlists: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Atomically persists custom user playlists in Android app storage."""
        try:
            return self._get_playlist_store().save(playlists or [])
        except Exception as e:
            logger.error(f"Failed to save mobile playlists: {e}")
            return {"success": False, "error": str(e)}

    def _purge_legacy_apk_cache(self) -> int:
        """Removes stale internal APK caches from older builds cleanly."""
        legacy_dir = os.path.join(self._app_files_dir, "cache", "updates")
        if not os.path.isdir(legacy_dir):
            return 0
        removed = 0
        try:
            for name in os.listdir(legacy_dir):
                full = os.path.join(legacy_dir, name)
                if os.path.isfile(full):
                    removed += os.path.getsize(full)
            shutil.rmtree(legacy_dir, ignore_errors=True)
        except OSError:
            pass
        return removed

    def check_for_updates(self, manual: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        with self._update_check_lock:
            if (
                not manual
                and self._last_update_result is not None
                and self._last_update_result.get("success")
                and (now - self._last_update_check_ts) <= 15.0
            ):
                return dict(self._last_update_result)
            try:
                res = self._update_checker.check_for_updates(manual=manual)
                if isinstance(res, dict) and res.get("success"):
                    self._last_update_check_ts = time.monotonic()
                    self._last_update_result = dict(res)
                return res
            except Exception as e:
                return {
                    "success": False,
                    "update_available": False,
                    "current_version": self.version,
                    "latest_version": self.version,
                    "error": str(e),
                }
