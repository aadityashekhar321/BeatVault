"""
In-Process API Router, Path Sandbox, and Media Resolver for BeatVault Android WebView.
Replaces loopback HTTP sockets with zero-port in-process Chaquopy routing over
HTTPS WebViewAssetLoader (`https://appassets.androidplatform.net/`).
"""

import os
import re
import json
import base64
import mimetypes
import tempfile
import threading
from urllib.parse import urlparse, parse_qs
from typing import Any, Dict, Optional, Tuple

from android_api import AndroidAppAPI
import ffmpeg_bridge

_init_lock = threading.Lock()
_api_instance: Optional[AndroidAppAPI] = None
_router_instance: Optional["BeatVaultLocalRouter"] = None


def _guess_mime(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".html"):
        return "text/html; charset=utf-8"
    if lower.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if lower.endswith(".css"):
        return "text/css; charset=utf-8"
    if lower.endswith(".json") or lower.endswith(".webmanifest"):
        return "application/json; charset=utf-8"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".mp3"):
        return "audio/mpeg"
    if lower.endswith(".flac"):
        return "audio/flac"
    if lower.endswith(".m4a"):
        return "audio/mp4"
    if lower.endswith(".opus"):
        return "audio/opus"
    if lower.endswith(".ogg"):
        return "audio/ogg"
    if lower.endswith(".wav"):
        return "audio/wav"
    if lower.endswith(".lrc"):
        return "text/plain; charset=utf-8"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _is_path_allowed(api: AndroidAppAPI, target_path: str) -> bool:
    if not target_path or not isinstance(target_path, str):
        return False
    real_target = os.path.realpath(target_path)
    allowed_media_exts = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".webm", ".lrc"}
    if os.path.splitext(real_target)[1].lower() not in allowed_media_exts:
        return False
    music_dir = os.path.realpath(
        api.get_settings().get("settings", {}).get("destination_folder") or api.get_default_folder()
    )
    default_dir = os.path.realpath(api.get_default_folder())
    app_music_dir = os.path.realpath(os.path.join(api._app_files_dir, "Music"))
    saf_cache_dir = os.path.realpath(os.path.join(api._app_files_dir, "cache", "saf_cache"))
    tmp_dir = os.path.realpath(tempfile.gettempdir())
    allowed_roots = [music_dir, default_dir, app_music_dir, saf_cache_dir, tmp_dir]
    audio_exts = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".webm"}
    if os.path.splitext(real_target)[1].lower() in audio_exts:
        for base_dir in (music_dir, default_dir):
            norm_base = os.path.splitdrive(base_dir)[1].replace("\\", "/")
            if norm_base.startswith(("/storage/", "/sdcard/", "/mnt/")):
                parent = os.path.dirname(base_dir)
                if os.path.basename(parent).lower() == "music":
                    allowed_roots.append(os.path.realpath(parent))
    for allowed in allowed_roots:
        try:
            if os.path.commonpath([allowed, real_target]) == allowed:
                return True
        except ValueError:
            pass
    return False


class BeatVaultLocalRouter:
    """Pure in-process request router and media resolver for Android WebView."""

    def __init__(self, api: AndroidAppAPI, static_root: str = ""):
        self.api = api
        self.static_root = static_root

    def read_static(self, rel_path: str) -> Optional[bytes]:
        clean = rel_path.lstrip("/").replace("..", "")
        if not clean:
            clean = "index.html"
        asset_bytes = ffmpeg_bridge.read_android_asset(f"mobile_gui/{clean}")
        if asset_bytes is not None:
            return asset_bytes
        if self.static_root:
            full = os.path.realpath(os.path.join(self.static_root, clean))
            root_abs = os.path.realpath(self.static_root)
            if os.path.commonpath([root_abs, full]) == root_abs and os.path.isfile(full):
                with open(full, "rb") as f:
                    return f.read()
        return None

    def resolve_readable_path(self, raw_path: str) -> Optional[str]:
        if not raw_path or not isinstance(raw_path, str):
            return None
        if raw_path.startswith("content://"):
            return self.api.materialize_saf_uri(raw_path)
        if _is_path_allowed(self.api, raw_path) and os.path.isfile(raw_path):
            return os.path.realpath(raw_path)
        return None

    @staticmethod
    def parse_byte_range(range_header: str, file_size: int) -> Tuple[int, int, int]:
        """Returns (status_code, start, end) for HTTP Range header handling."""
        if file_size <= 0:
            return (416, 0, -1)
        if not range_header:
            return (200, 0, file_size - 1)
        m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
        if not m:
            return (200, 0, file_size - 1)
        s_str, e_str = m.group(1), m.group(2)
        if not s_str and not e_str:
            return (416, 0, -1)
        if s_str:
            start = int(s_str)
            end = int(e_str) if e_str else file_size - 1
        else:
            suffix = int(e_str)
            if suffix <= 0:
                return (416, 0, -1)
            start = max(0, file_size - suffix)
            end = file_size - 1
        if start < 0 or start >= file_size or start > end:
            return (416, 0, -1)
        return (206, start, min(end, file_size - 1))

    def _find_or_extract_cover(self, raw_path: str) -> Optional[Tuple[bytes, str]]:
        if raw_path:
            cached_cover = self.api.get_cached_cover(raw_path)
            if cached_cover:
                return cached_cover
        resolved_file = self.resolve_readable_path(raw_path)
        if resolved_file and os.path.isfile(resolved_file):
            cover = self.api.extract_embedded_cover_bytes(resolved_file)
            if cover:
                self.api.save_cached_cover(raw_path, cover[0], cover[1])
                return cover
        return None

    def get_cover_payload(self, raw_path: str) -> Tuple[int, str, bytes]:
        cover = self._find_or_extract_cover(raw_path)
        if cover:
            img_bytes, mime = cover
            return (200, mime, img_bytes)
        fallback = self.read_static("assets/icon_transparent.png") or b""
        return (200 if fallback else 404, "image/png", fallback)

    def dispatch_api(self, method: str, path_with_query: str, body_json: str = "") -> Tuple[int, Any]:
        parsed = urlparse(path_with_query or "/")
        route = parsed.path
        qs = parse_qs(parsed.query)
        upper_method = str(method or "GET").upper()
        api = self.api

        if upper_method == "GET":
            if route == "/api/health":
                return (200, {"ok": True, "version": api.version, "port": 0, "transport": "in-process-https"})
            if route == "/api/get_settings":
                return (200, api.get_settings())
            if route == "/api/get_default_folder":
                return (200, {"folder": api.get_default_folder()})
            if route == "/api/get_library_tracks":
                return (200, api.get_library_tracks(qs.get("folder", [""])[0]))
            if route == "/api/get_storage_stats":
                return (200, api.get_storage_stats(qs.get("folder", [""])[0]))
            if route == "/api/poll_events":
                try:
                    since = int(qs.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                return (200, api.poll_events(since))
            if route == "/api/get_status":
                return (200, api.get_status())
            if route == "/api/pause_download":
                return (200, api.pause_download())
            if route == "/api/resume_download":
                return (200, api.resume_download())
            if route == "/api/cancel_download":
                return (200, api.cancel_download())
            if route == "/api/get_version_info":
                return (200, api.get_version_info())
            if route == "/api/get_user_playlists":
                return (200, api.get_user_playlists())
            if route == "/api/discover_music":
                try:
                    lim = int(qs.get("limit", ["24"])[0])
                except ValueError:
                    lim = 24
                return (
                    200,
                    api.discover_music(
                        qs.get("query", [""])[0],
                        qs.get("category", qs.get("genre", ["trending"]))[0],
                        lim,
                        qs.get("region", ["us"])[0],
                    ),
                )
            return (404, {"success": False, "error": "Unknown API endpoint"})

        if upper_method == "POST":
            try:
                payload = json.loads(body_json) if body_json else {}
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}

            if route == "/api/save_settings":
                return (200, api.save_settings(payload.get("settings", payload)))
            if route == "/api/reset_settings":
                return (200, api.reset_settings())
            if route == "/api/load_playlist":
                return (200, api.load_playlist(payload.get("url", "")))
            if route == "/api/search_single_song":
                return (200, api.search_single_song(payload.get("query", "")))
            if route == "/api/get_online_stream_url":
                return (
                    200,
                    api.get_online_stream_url(
                        payload.get("title", ""),
                        payload.get("artist", ""),
                        payload.get("track_id", ""),
                        payload.get("url", ""),
                        bool(payload.get("force_refresh", False)),
                    ),
                )
            if route == "/api/scan_duplicates":
                return (200, api.scan_duplicates(payload.get("tracks", []), payload.get("folder", "")))
            if route == "/api/start_download":
                return (
                    200,
                    api.start_download(
                        tracks=payload.get("tracks", []),
                        destination_folder=payload.get("folder", ""),
                        playlist_title=payload.get("title", "BeatVault Playlist"),
                        audio_quality=payload.get("quality", "192"),
                        filename_template=payload.get("filename_template", "title_artist"),
                        embed_lyrics=payload.get("embed_lyrics", True),
                        save_lrc_file=payload.get("save_lrc_file", True),
                        concurrency=payload.get("concurrency", 2),
                        embed_artwork=payload.get("embed_artwork", None),
                        auto_skip_duplicates=payload.get("auto_skip_duplicates", None),
                    ),
                )
            if route == "/api/respond_duplicate":
                return (200, api.respond_duplicate(payload.get("decision", "skip"), payload.get("apply_to_all", False)))
            if route == "/api/pause_download":
                return (200, api.pause_download())
            if route == "/api/resume_download":
                return (200, api.resume_download())
            if route == "/api/cancel_download":
                return (200, api.cancel_download())
            if route == "/api/cancel_track":
                return (
                    200,
                    api.cancel_track(
                        payload.get("track_id", ""),
                        payload.get("title", ""),
                        payload.get("artist", ""),
                    ),
                )
            if route == "/api/get_lyrics":
                return (
                    200,
                    api.get_lyrics(
                        payload.get("title", ""),
                        payload.get("artist", ""),
                        payload.get("duration_sec", None),
                        payload.get("file_path", None),
                        bool(payload.get("force_online", False)),
                    ),
                )
            if route == "/api/save_lyrics_offset":
                return (
                    200,
                    api.save_lyrics_offset(
                        file_path=payload.get("file_path", ""),
                        offset_sec=payload.get("offset_sec", 0.0),
                        synced_text=payload.get("synced_text", ""),
                    ),
                )
            if route == "/api/get_library_tracks":
                return (200, api.get_library_tracks(payload.get("folder_path", "")))
            if route == "/api/discover_music":
                return (
                    200,
                    api.discover_music(
                        payload.get("query", ""),
                        payload.get("category", "trending"),
                        payload.get("limit", 24),
                        payload.get("region", "us"),
                    ),
                )
            if route == "/api/get_recommendations":
                return (
                    200,
                    api.get_recommendations(
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("exclude_titles", []),
                        payload.get("limit", 18),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/get_user_playlists":
                return (200, api.get_user_playlists())
            if route == "/api/save_user_playlists":
                return (200, api.save_user_playlists(payload.get("playlists", [])))
            if route == "/api/get_storage_stats":
                return (200, api.get_storage_stats(payload.get("folder_path", "")))
            if route == "/api/delete_library_track":
                return (200, api.delete_library_track(payload.get("file_path", "")))
            if route == "/api/clear_cache":
                return (200, api.clear_cache())
            if route == "/api/check_for_updates":
                return (200, api.check_for_updates(bool(payload.get("manual", False))))
            if route == "/api/set_storage_location":
                if payload.get("reset"):
                    return (200, api.set_public_subfolder("BeatVault", export_public=True))
                if payload.get("custom_tree_uri"):
                    return (
                        200,
                        api.apply_android_folder_selection(
                            payload.get("custom_tree_uri", ""),
                            payload.get("destination_display", ""),
                        ),
                    )
                export_pub = payload.get("export_public_music", payload.get("export_public", None))
                return (
                    200,
                    api.set_public_subfolder(
                        payload.get("public_subfolder", "BeatVault"),
                        export_public=export_pub,
                    ),
                )
            if route == "/api/set_storage_mode":
                return (
                    200,
                    api.set_storage_mode(
                        mode=payload.get("mode") or payload.get("storage_mode") or "public",
                        subfolder=payload.get("subfolder") or payload.get("public_subfolder") or "",
                        tree_uri=payload.get("tree_uri") or payload.get("custom_tree_uri") or "",
                        display_path=payload.get("display_path") or payload.get("destination_display") or "",
                    ),
                )
            return (404, {"success": False, "error": "Unknown API endpoint"})

        return (405, {"success": False, "error": "Method not allowed"})


def init_backend(app_files_dir: str, default_music_dir: str, static_root: str = "") -> bool:
    """Initializes the singleton AndroidAppAPI & BeatVaultLocalRouter in-process via Chaquopy."""
    global _api_instance, _router_instance
    with _init_lock:
        if _api_instance is None:
            _api_instance = AndroidAppAPI(app_files_dir=app_files_dir, default_music_dir=default_music_dir)
        if _router_instance is None:
            _router_instance = BeatVaultLocalRouter(_api_instance, static_root=static_root)
    return True


def get_api() -> Optional[AndroidAppAPI]:
    return _api_instance


def get_router() -> Optional[BeatVaultLocalRouter]:
    return _router_instance


def dispatch_api_json(method: str, path_with_query: str, body_json: str = "") -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"success": False, "error": "BeatVault backend not initialized"})
    _, data = router.dispatch_api(method, path_with_query, body_json)
    return json.dumps(data, ensure_ascii=False)


def resolve_stream_path(raw_path: str) -> str:
    router = _router_instance
    if router is None:
        return ""
    return router.resolve_readable_path(raw_path) or ""


def get_cover_payload_json(raw_path: str) -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"found": False})
    cover = router._find_or_extract_cover(raw_path)
    if cover:
        img_bytes, mime = cover
        return json.dumps({
            "found": True,
            "mime": mime,
            "b64": base64.b64encode(img_bytes).decode("ascii"),
        })
    return json.dumps({"found": False})


def get_online_stream_target_json(stream_key: str, force_refresh: bool = False) -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"found": False})
    resolver = getattr(router.api, "_stream_resolver", None)
    if resolver is None:
        return json.dumps({"found": False})
    target = resolver.get_stream_target(stream_key, force_refresh=bool(force_refresh))
    return json.dumps(target)
