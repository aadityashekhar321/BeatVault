"""
Embedded Local Loopback HTTP Server for BeatVault Android WebView.
Serves static mobile GUI assets, JSON API endpoints, embedded artwork,
and byte-range (HTTP 206) audio streaming for local MP3/FLAC playback.
"""

import os
import re
import json
import mimetypes
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from typing import Optional

from android_api import AndroidAppAPI
import ffmpeg_bridge

_server_instance: Optional[ThreadingHTTPServer] = None
_server_thread: Optional[threading.Thread] = None
_api_instance: Optional[AndroidAppAPI] = None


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
    abs_target = os.path.abspath(target_path)
    music_dir = os.path.abspath(api.get_settings().get("settings", {}).get("destination_folder") or api.get_default_folder())
    default_dir = os.path.abspath(api.get_default_folder())
    tmp_dir = os.path.abspath(tempfile.gettempdir())
    for allowed in (music_dir, default_dir, tmp_dir):
        try:
            if os.path.commonpath([allowed, abs_target]) == allowed:
                return True
        except ValueError:
            pass
    return False


class BeatVaultMobileServer:
    def __init__(self, api: AndroidAppAPI, static_root: str = "", port: int = 18765):
        self.api = api
        self.static_root = static_root
        self.preferred_port = port
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.bound_port: int = 0

    def _read_static(self, rel_path: str) -> Optional[bytes]:
        clean = rel_path.lstrip("/").replace("..", "")
        if not clean:
            clean = "index.html"
        # 1. Try Android APK AssetReader via Chaquopy bridge
        asset_bytes = ffmpeg_bridge.read_android_asset(f"mobile_gui/{clean}")
        if asset_bytes is not None:
            return asset_bytes
        # 2. Fallback filesystem static_root (for desktop/unit tests)
        if self.static_root:
            full = os.path.abspath(os.path.join(self.static_root, clean))
            root_abs = os.path.abspath(self.static_root)
            if os.path.commonpath([root_abs, full]) == root_abs and os.path.isfile(full):
                with open(full, "rb") as f:
                    return f.read()
        return None

    def build_handler(self):
        server_ref = self
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _safe_write(self, data: bytes) -> None:
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _send_json(self, data, status: int = 200):
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._safe_write(raw)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _read_json_body(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def _resolve_readable_path(self, raw_path: str) -> Optional[str]:
                if not raw_path:
                    return None
                if raw_path.startswith("content://"):
                    return api.materialize_saf_uri(raw_path)
                if _is_path_allowed(api, raw_path) and os.path.isfile(raw_path):
                    return raw_path
                return None

            def _serve_audio_stream(self, file_path: str, head_only: bool = False):
                resolved = self._resolve_readable_path(file_path)
                if not resolved or not os.path.isfile(resolved):
                    self._send_json({"success": False, "error": "Audio file not found"}, status=404)
                    return
                file_path = resolved

                file_size = os.path.getsize(file_path)
                mime = _guess_mime(file_path)
                range_header = self.headers.get("Range")

                start = 0
                end = file_size - 1
                status_code = 200

                if range_header:
                    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
                    if m:
                        s_str, e_str = m.group(1), m.group(2)
                        if s_str:
                            start = int(s_str)
                            end = int(e_str) if e_str else file_size - 1
                        elif e_str:
                            suffix = int(e_str)
                            start = max(0, file_size - suffix)
                            end = file_size - 1
                        if start >= file_size or start > end:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{file_size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, file_size - 1)
                        status_code = 206

                content_len = (end - start) + 1
                self.send_response(status_code)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(content_len))
                if status_code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.end_headers()

                if head_only:
                    return

                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = content_len
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            break
                        remaining -= len(chunk)

            def do_HEAD(self):
                parsed = urlparse(self.path)
                if parsed.path == "/api/stream":
                    qs = parse_qs(parsed.query)
                    file_path = qs.get("path", [""])[0]
                    self._serve_audio_stream(file_path, head_only=True)
                    return
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)

                if parsed.path == "/api/health":
                    self._send_json({"ok": True, "version": api.version, "port": server_ref.bound_port})
                    return

                if parsed.path == "/api/get_settings":
                    self._send_json(api.get_settings())
                    return

                if parsed.path == "/api/get_default_folder":
                    self._send_json({"folder": api.get_default_folder()})
                    return

                if parsed.path == "/api/get_library_tracks":
                    folder = qs.get("folder", [""])[0]
                    self._send_json(api.get_library_tracks(folder))
                    return

                if parsed.path == "/api/poll_events":
                    try:
                        since = int(qs.get("since", ["0"])[0])
                    except ValueError:
                        since = 0
                    self._send_json(api.poll_events(since))
                    return

                if parsed.path == "/api/get_status":
                    self._send_json(api.get_status())
                    return

                if parsed.path == "/api/pause_download":
                    self._send_json(api.pause_download())
                    return

                if parsed.path == "/api/resume_download":
                    self._send_json(api.resume_download())
                    return

                if parsed.path == "/api/cancel_download":
                    self._send_json(api.cancel_download())
                    return

                if parsed.path == "/api/get_version_info":
                    self._send_json(api.get_version_info())
                    return

                if parsed.path == "/api/get_update_download_status":
                    self._send_json(api.get_update_download_status())
                    return

                if parsed.path == "/api/stream":
                    file_path = qs.get("path", [""])[0]
                    self._serve_audio_stream(file_path, head_only=False)
                    return

                if parsed.path == "/api/cover":
                    raw_file = qs.get("path", [""])[0]
                    resolved_file = self._resolve_readable_path(raw_file)
                    if resolved_file and os.path.isfile(resolved_file):
                        cover = api.extract_embedded_cover_bytes(resolved_file)
                        if cover:
                            img_bytes, mime = cover
                            self.send_response(200)
                            self.send_header("Content-Type", mime)
                            self.send_header("Content-Length", str(len(img_bytes)))
                            self.send_header("Cache-Control", "max-age=3600")
                            self.end_headers()
                            self._safe_write(img_bytes)
                            return
                    # Fallback to bundled BeatVault artwork icon
                    fallback = server_ref._read_static("assets/icon_transparent.png") or b""
                    self.send_response(200 if fallback else 404)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(fallback)))
                    self.end_headers()
                    if fallback:
                        self._safe_write(fallback)
                    return

                rel = "index.html" if parsed.path in ("", "/") else parsed.path.lstrip("/")
                data = server_ref._read_static(rel)
                if data is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", _guess_mime(rel))
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self._safe_write(data)
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                parsed = urlparse(self.path)
                payload = self._read_json_body()

                if parsed.path == "/api/save_settings":
                    self._send_json(api.save_settings(payload.get("settings", payload)))
                elif parsed.path == "/api/load_playlist":
                    self._send_json(api.load_playlist(payload.get("url", "")))
                elif parsed.path == "/api/search_single_song":
                    self._send_json(api.search_single_song(payload.get("query", "")))
                elif parsed.path == "/api/scan_duplicates":
                    self._send_json(api.scan_duplicates(payload.get("tracks", []), payload.get("folder", "")))
                elif parsed.path == "/api/start_download":
                    self._send_json(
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
                        )
                    )
                elif parsed.path == "/api/respond_duplicate":
                    self._send_json(
                        api.respond_duplicate(
                            payload.get("decision", "skip"),
                            payload.get("apply_to_all", False),
                        )
                    )
                elif parsed.path == "/api/pause_download":
                    self._send_json(api.pause_download())
                elif parsed.path == "/api/resume_download":
                    self._send_json(api.resume_download())
                elif parsed.path == "/api/cancel_download":
                    self._send_json(api.cancel_download())
                elif parsed.path == "/api/cancel_track":
                    self._send_json(
                        api.cancel_track(
                            payload.get("track_id", ""),
                            payload.get("title", ""),
                            payload.get("artist", ""),
                        )
                    )
                elif parsed.path == "/api/get_lyrics":
                    self._send_json(
                        api.get_lyrics(
                            payload.get("title", ""),
                            payload.get("artist", ""),
                            payload.get("duration_sec", None),
                            payload.get("file_path", None),
                        )
                    )
                elif parsed.path == "/api/get_library_tracks":
                    self._send_json(api.get_library_tracks(payload.get("folder_path", "")))
                elif parsed.path == "/api/delete_library_track":
                    self._send_json(api.delete_library_track(payload.get("file_path", "")))
                elif parsed.path == "/api/clear_cache":
                    self._send_json(api.clear_cache())
                elif parsed.path == "/api/check_for_updates":
                    self._send_json(api.check_for_updates(bool(payload.get("manual", False))))
                elif parsed.path == "/api/download_app_update":
                    self._send_json(
                        api.download_app_update(
                            download_url=payload.get("download_url", ""),
                            version=payload.get("version", ""),
                            expected_size=payload.get("expected_size", 0),
                        )
                    )
                elif parsed.path == "/api/cancel_app_update":
                    self._send_json(api.cancel_app_update())
                elif parsed.path == "/api/set_storage_location":
                    if payload.get("reset"):
                        self._send_json(api.set_public_subfolder("BeatVault"))
                    elif payload.get("custom_tree_uri"):
                        self._send_json(
                            api.apply_android_folder_selection(
                                payload.get("custom_tree_uri", ""),
                                payload.get("destination_display", ""),
                            )
                        )
                    else:
                        self._send_json(api.set_public_subfolder(payload.get("public_subfolder", "BeatVault")))
                else:
                    self._send_json({"success": False, "error": "Unknown API endpoint"}, status=404)

        return Handler

    def start(self) -> int:
        handler = self.build_handler()
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", self.preferred_port), handler)
        except OSError:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.bound_port = self.httpd.server_address[1]
        return self.bound_port

    def serve_forever(self):
        if self.httpd:
            self.httpd.serve_forever()

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def start_server(app_files_dir: str, default_music_dir: str, static_root: str = "") -> int:
    """Entrypoint called from Android Kotlin via Chaquopy."""
    global _server_instance, _server_thread, _api_instance
    if _server_instance is not None:
        return _server_instance.server_address[1]

    _api_instance = AndroidAppAPI(app_files_dir=app_files_dir, default_music_dir=default_music_dir)
    srv = BeatVaultMobileServer(_api_instance, static_root=static_root)
    port = srv.start()
    _server_instance = srv.httpd
    _server_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    _server_thread.start()
    return port


def get_api() -> Optional[AndroidAppAPI]:
    return _api_instance
