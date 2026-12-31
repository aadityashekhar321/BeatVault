import os
import re
import sys
import json
import queue
import logging
import argparse
import mimetypes
import posixpath
import webbrowser
from urllib.parse import urlparse, parse_qs, unquote
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import threading

# Configure Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("main")

# Add current directory to path (Supports PyInstaller frozen binary)
if getattr(sys, 'frozen', False):
    current_dir = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
else:
    current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

import static_ffmpeg
try:
    static_ffmpeg.add_paths()
    logger.info("Static FFmpeg initialized.")
except Exception as e:
    logger.warning(f"Static FFmpeg path init warning: {e}")

from api import AppAPI, stream_proxy_request, cover_proxy_request
from version import __version__, APP_NAME, APP_TITLE
from tray_and_media_service import SystemTrayService, GlobalMediaKeyService

def run_desktop_app():
    """Launches the native desktop window using pywebview with tray and media keys."""
    import webview

    html_file = os.path.join(current_dir, "gui", "index.html")
    if not os.path.exists(html_file):
        raise FileNotFoundError(f"GUI file not found: {html_file}")

    app_api = AppAPI()
    
    logger.info("Creating desktop window...")
    window = webview.create_window(
        title=f"{APP_TITLE} v{__version__}",
        url=f"file:///{html_file.replace(os.sep, '/')}",
        js_api=app_api,
        width=1120,
        height=780,
        min_size=(880, 620),
        background_color="#000000"
    )

    app_api.set_window(window)

    # Initialize System Tray and Global Media Keys
    icon_path = os.path.join(current_dir, "assets", "icon.png")

    def on_media_play_pause():
        logger.info("Global Media Key: Play/Pause triggered")
        app_api.trigger_media_key("play_pause")

    def on_media_next():
        logger.info("Global Media Key: Next Track triggered")
        app_api.trigger_media_key("next")

    def on_media_prev():
        logger.info("Global Media Key: Prev Track triggered")
        app_api.trigger_media_key("prev")

    # Start global media keys
    media_keys = GlobalMediaKeyService(
        on_play_pause=on_media_play_pause,
        on_next=on_media_next,
        on_prev=on_media_prev
    )
    media_keys.start()

    # Start system tray
    def on_tray_show():
        if window:
            window.show()
            window.restore()

    def on_tray_quit():
        media_keys.stop()
        if window:
            window.destroy()

    tray = SystemTrayService(
        icon_path=icon_path,
        on_show=on_tray_show,
        on_toggle_play=on_media_play_pause,
        on_next=on_media_next,
        on_prev=on_media_prev,
        on_quit=on_tray_quit
    )
    tray.start()
    app_api.set_tray_service(tray)
    
    webview_storage = os.path.join(
        os.getenv("APPDATA") or os.path.expanduser("~"),
        "BeatVault",
        "webview_cache",
    )
    logger.info("Starting pywebview loop...")
    try:
        webview.start(debug=False, private_mode=False, storage_path=webview_storage)
    finally:
        if app_api.current_worker and getattr(app_api.current_worker, "stats", {}).get("is_active"):
            app_api.cancel_download()
            worker_thread = getattr(app_api, "_worker_thread", None)
            if worker_thread and worker_thread.is_alive():
                worker_thread.join(timeout=2.0)
        media_keys.stop()
        tray.stop()
        try:
            app_api.close_stream_proxy()
        except Exception:
            pass


def _create_browser_request_handler(app_api: AppAPI, event_queue: queue.Queue):
    """Creates an HTTP request handler bound to app_api and event_queue for browser fallback mode."""
    audio_mime_map = {
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
    }

    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass  # suppress default log spam

        def _safe_write_body(self, body_bytes: bytes) -> bool:
            try:
                if body_bytes:
                    self.wfile.write(body_bytes)
                return True
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                return False

        def _allowed_origin(self) -> str:
            origin = (self.headers.get("Origin") or "").strip()
            if not origin or origin.lower() == "null":
                return ""
            try:
                parsed = urlparse(origin)
                host = (parsed.hostname or "").lower()
                if parsed.scheme.lower() in ("http", "https") and host in ("127.0.0.1", "localhost", "::1"):
                    return origin
            except Exception:
                pass
            return ""

        def _is_loopback_request(self) -> bool:
            raw_host = (self.headers.get("Host") or "").strip()
            if raw_host:
                try:
                    parsed_host = (urlparse(f"//{raw_host}").hostname or "").lower()
                except Exception:
                    return False
                if parsed_host not in ("127.0.0.1", "localhost", "::1"):
                    return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin and not self._allowed_origin():
                return False
            return True

        def _send_empty(self, status_code: int = 404, close_conn: bool = False) -> None:
            self.send_response(status_code)
            self.send_header("Content-Length", "0")
            allowed_origin = self._allowed_origin()
            if allowed_origin:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")
            if close_conn:
                self.send_header("Connection", "close")
            self.end_headers()

        def _serve_asset(self, raw_path: str):
            norm_path = posixpath.normpath(unquote(raw_path or ""))
            if not norm_path.startswith("/assets/"):
                self._send_empty(404)
                return
            rel_asset = norm_path[len("/assets/"):].lstrip("/")
            assets_root = os.path.abspath(os.path.join(current_dir, "assets"))
            target_asset = os.path.abspath(os.path.join(assets_root, rel_asset))
            try:
                in_assets = os.path.commonpath([assets_root, target_asset]) == assets_root
            except ValueError:
                in_assets = False
            if not in_assets or not os.path.isfile(target_asset):
                self._send_empty(404)
                return

            ctype, _ = mimetypes.guess_type(target_asset)
            with open(target_asset, "rb") as af:
                data = af.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self._safe_write_body(data)

        def _handle_audio_stream(self, raw_file_path: str, head_only: bool = False):
            if not raw_file_path or not isinstance(raw_file_path, str):
                self._send_empty(400, close_conn=True)
                return

            settings_folder = app_api.get_settings().get("settings", {}).get("destination_folder")
            allowed_roots = [
                os.path.realpath(settings_folder or app_api.get_default_folder()),
                os.path.realpath(app_api.get_default_folder()),
            ]
            abs_target = os.path.realpath(raw_file_path)
            in_allowed = False
            for root in allowed_roots:
                try:
                    if os.path.commonpath([root, abs_target]) == root:
                        in_allowed = True
                        break
                except ValueError:
                    pass
            if not in_allowed:
                self._send_empty(403, close_conn=True)
                return

            ext = os.path.splitext(abs_target)[1].lower()
            if ext not in audio_mime_map or not os.path.isfile(abs_target):
                self._send_empty(404, close_conn=True)
                return

            total_size = os.path.getsize(abs_target)
            mime_type = audio_mime_map[ext]
            range_header = self.headers.get("Range")

            start = 0
            end = max(0, total_size - 1)
            is_partial = False

            if range_header:
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else max(0, total_size - 1)
                else:
                    suffix_len = int(m.group(2))
                    start = max(0, total_size - suffix_len)
                    end = max(0, total_size - 1)

                if total_size == 0 or start >= total_size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                end = min(end, total_size - 1)
                is_partial = True

            length = (end - start + 1) if total_size > 0 else 0
            self.send_response(206 if is_partial else 200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
            if is_partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
            self.end_headers()

            if not head_only and length > 0:
                with open(abs_target, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        if not self._safe_write_body(chunk):
                            break
                        remaining -= len(chunk)

        def do_GET(self):
            if not self._is_loopback_request():
                self._send_empty(403, close_conn=True)
                return
            parsed = urlparse(self.path)
            if parsed.path == "/" or parsed.path == "/index.html":
                html_path = os.path.join(current_dir, "gui", "index.html")
                with open(html_path, "r", encoding="utf-8") as f:
                    content = f.read()

                # Inject browser compatibility shim for window.pywebview.api
                shim = """
                <script>
                  window.__beatvaultBackendMode = 'http';
                  window.__beatvaultMockPywebview = false;
                  window.pywebview = {
                    api: {
                      get_default_folder: async () => {
                        const r = await fetch('/api/get_default_folder');
                        const data = await r.json();
                        return data.folder;
                      },
                      select_folder: async () => {
                        const r = await fetch('/api/select_folder');
                        const data = await r.json();
                        return data.folder;
                      },
                      open_folder: async (folder) => {
                        const r = await fetch('/api/open_folder', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({folder})
                        });
                        return await r.json();
                      },
                      validate_folder: async (folder) => {
                        const r = await fetch('/api/validate_folder', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({folder})
                        });
                        return await r.json();
                      },
                      load_playlist: async (url) => {
                        const r = await fetch('/api/load_playlist', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({url})
                        });
                        return await r.json();
                      },
                      scan_duplicates: async (tracks, folder) => {
                        const r = await fetch('/api/scan_duplicates', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({tracks, folder})
                        });
                        return await r.json();
                      },
                      search_single_song: async (query) => {
                        const r = await fetch('/api/search_single_song', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({query})
                        });
                        return await r.json();
                      },
                      get_online_stream_url: async (title = '', artist = '', track_id = '', url = '', force_refresh = false) => {
                        const r = await fetch('/api/get_online_stream_url', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({title, artist, track_id, url, force_refresh})
                        });
                        return await r.json();
                      },
                      get_audio_data: async (file_path) => {
                        const r = await fetch('/api/get_audio_data', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({file_path})
                        });
                        return await r.json();
                      },
                      start_download: async (tracks, folder, title, quality, filename_template, embed_lyrics, save_lrc_file, concurrency, embed_artwork, auto_skip_duplicates) => {
                        const r = await fetch('/api/start_download', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({tracks, folder, title, quality, filename_template, embed_lyrics, save_lrc_file, concurrency, embed_artwork, auto_skip_duplicates})
                        });
                        return await r.json();
                      },
                      get_settings: async () => {
                        const r = await fetch('/api/get_settings');
                        return await r.json();
                      },
                      save_settings: async (settings) => {
                        const r = await fetch('/api/save_settings', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({settings})
                        });
                        return await r.json();
                      },
                      get_equalizer_settings: async () => {
                        const r = await fetch('/api/get_equalizer_settings');
                        return await r.json();
                      },
                      save_equalizer_settings: async (equalizer) => {
                        const r = await fetch('/api/save_equalizer_settings', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({equalizer})
                        });
                        return await r.json();
                      },
                      respond_duplicate: async (...args) => {
                        let decision = 'skip';
                        let apply_to_all = false;
                        if (args.length >= 3) {
                          decision = args[1];
                          apply_to_all = Boolean(args[2]);
                        } else if (args.length === 2) {
                          decision = args[0];
                          apply_to_all = Boolean(args[1]);
                        } else if (args.length === 1) {
                          decision = args[0];
                        }
                        const r = await fetch('/api/respond_duplicate', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({decision, apply_to_all})
                        });
                        return await r.json();
                      },
                      pause_download: async () => {
                        const r = await fetch('/api/pause_download');
                        return await r.json();
                      },
                      resume_download: async () => {
                        const r = await fetch('/api/resume_download');
                        return await r.json();
                      },
                      cancel_download: async () => {
                        const r = await fetch('/api/cancel_download');
                        return await r.json();
                      },
                      cancel_track: async (track_id, title, artist) => {
                        const r = await fetch('/api/cancel_track', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({track_id, title, artist})
                        });
                        return await r.json();
                      },
                      get_status: async () => {
                        const r = await fetch('/api/get_status');
                        return await r.json();
                      },
                      get_downloads: async () => {
                        const r = await fetch('/api/get_downloads');
                        return await r.json();
                      },
                      minimize_to_tray: async () => {
                        const r = await fetch('/api/minimize_to_tray');
                        return await r.json();
                      },
                      restore_from_tray: async () => {
                        const r = await fetch('/api/restore_from_tray');
                        return await r.json();
                      },
                      get_version_info: async () => {
                        const r = await fetch('/api/get_version_info');
                        return await r.json();
                      },
                      check_for_updates: async (manual = false) => {
                        const r = await fetch('/api/check_for_updates', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({manual})
                        });
                        return await r.json();
                      },
                      open_release_page: async (url) => {
                        const r = await fetch('/api/open_release_page', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({url})
                        });
                        return await r.json();
                      },
                      get_lyrics: async (title = '', artist = '', duration_sec = null, file_path = null, force_online = false) => {
                        const r = await fetch('/api/get_lyrics', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({title, artist, duration_sec, file_path, force_online})
                        });
                        return await r.json();
                      },
                      save_lyrics_offset: async (file_path = '', offset_sec = 0, synced_text = '') => {
                        const r = await fetch('/api/save_lyrics_offset', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({file_path, offset_sec, synced_text})
                        });
                        return await r.json();
                      },
                      get_cover_base_url: async () => window.location.origin,
                      get_proxy_base_url: async () => ({ success: true, proxy_base: window.location.origin }),
                      get_local_stream_url: async (file_path = '') => {
                        const r = await fetch('/api/get_local_stream_url', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({file_path})
                        });
                        return await r.json();
                      },
                      get_library_tracks: async (folder_path = '') => {
                        const r = await fetch('/api/get_library_tracks', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({folder_path})
                        });
                        return await r.json();
                      },
                      discover_music: async (query = '', category = 'trending', limit = 24, region = 'us', force_refresh = false) => {
                        const r = await fetch('/api/discover_music', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({query, category, limit, region, force_refresh})
                        });
                        return await r.json();
                      },
                      get_recommendations: async (seed_artists = [], seed_genres = [], exclude_titles = [], limit = 18, region = 'us', variation = 0, avoid_artists = [], artist_profiles = [], mix_mode = 'balanced') => {
                        const r = await fetch('/api/get_recommendations', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({seed_artists, seed_genres, exclude_titles, limit, region, variation, avoid_artists, artist_profiles, mix_mode})
                        });
                        return await r.json();
                      },
                      get_daily_mixes: async (artist_profiles = [], exclude_titles = [], avoid_artists = [], limit_per_mix = 50, region = 'us', variation = 0) => {
                        const r = await fetch('/api/get_daily_mixes', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({artist_profiles, exclude_titles, avoid_artists, limit_per_mix, region, variation})
                        });
                        return await r.json();
                      },
                      get_fresh_radar: async (seed_artists = [], seed_genres = [], exclude_titles = [], played_keys = [], vault_keys = [], avoid_artists = [], limit = 45, region = 'us', variation = 0) => {
                        const r = await fetch('/api/get_fresh_radar', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({seed_artists, seed_genres, exclude_titles, played_keys, vault_keys, avoid_artists, limit, region, variation})
                        });
                        return await r.json();
                      },
                      get_mood_mix: async (mood_key = 'chill', seed_artists = [], seed_genres = [], exclude_titles = [], avoid_artists = [], limit = 50, region = 'us', variation = 0, artist_profiles = [], mix_mode = 'balanced') => {
                        const r = await fetch('/api/get_mood_mix', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({mood_key, seed_artists, seed_genres, exclude_titles, avoid_artists, limit, region, variation, artist_profiles, mix_mode})
                        });
                        return await r.json();
                      },
                      get_home_playlists: async (seed_artists = [], seed_genres = [], avoid_artists = [], region = 'us', local_tracks = null, variation = 0) => {
                        const r = await fetch('/api/get_home_playlists', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({seed_artists, seed_genres, avoid_artists, region, local_tracks, variation})
                        });
                        return await r.json();
                      },
                      get_time_of_day_mix: async (seed_artists = [], seed_genres = [], exclude_titles = [], limit = 14, region = 'us', variation = 0, hour = null, avoid_artists = [], artist_profiles = [], mix_mode = 'balanced') => {
                        const r = await fetch('/api/get_time_of_day_mix', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({seed_artists, seed_genres, exclude_titles, limit, region, variation, hour, avoid_artists, artist_profiles, mix_mode})
                        });
                        return await r.json();
                      },
                      get_song_radio: async (seed_title = '', seed_artist = '', seed_genre = '', exclude_titles = [], limit = 45, region = 'us', mode = 'song', avoid_artists = [], mix_mode = 'balanced') => {
                        const r = await fetch('/api/get_song_radio', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({seed_title, seed_artist, seed_genre, exclude_titles, limit, region, mode, avoid_artists, mix_mode})
                        });
                        return await r.json();
                      },
                      generate_smart_playlist: async (prompt = '', vibe_key = '', mix_mode = 'balanced', limit = 35, region = 'us', seed_artists = [], seed_genres = [], artist_profiles = [], exclude_titles = [], avoid_artists = [], local_tracks = null, variation = 0) => {
                        const r = await fetch('/api/generate_smart_playlist', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({prompt, vibe_key, mix_mode, limit, region, seed_artists, seed_genres, artist_profiles, exclude_titles, avoid_artists, local_tracks, variation})
                        });
                        return await r.json();
                      },
                      suggest_playlist_additions: async (playlist_tracks = [], playlist_name = '', limit = 12, region = 'us', exclude_titles = [], avoid_artists = [], local_tracks = null, variation = 0) => {
                        const r = await fetch('/api/suggest_playlist_additions', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({playlist_tracks, playlist_name, limit, region, exclude_titles, avoid_artists, local_tracks, variation})
                        });
                        return await r.json();
                      },
                      get_user_playlists: async () => {
                        const r = await fetch('/api/get_user_playlists');
                        return await r.json();
                      },
                      save_user_playlists: async (playlists = []) => {
                        const r = await fetch('/api/save_user_playlists', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({playlists})
                        });
                        return await r.json();
                      },
                      save_lyric_card_png: async (data_url, default_name = 'BeatVault-Lyric-Card.png') => {
                        const r = await fetch('/api/save_lyric_card_png', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({data_url, default_name})
                        });
                        return await r.json();
                      },
                      toggle_pip_mode: async (enable = null) => {
                        const r = await fetch('/api/toggle_pip_mode', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({enable})
                        });
                        return await r.json();
                      },
                      get_window_position: async () => {
                        const r = await fetch('/api/get_window_position', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
                        return await r.json();
                      },
                      move_pip_window: async (target_x = null, target_y = null, dx = 0, dy = 0) => {
                        const r = await fetch('/api/move_pip_window', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({target_x, target_y, dx, dy})
                        });
                        return await r.json();
                      },
                      nudge_window_repaint: async () => {
                        const r = await fetch('/api/nudge_window_repaint', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
                        return await r.json();
                      },
                      clear_cache: async () => {
                        const r = await fetch('/api/clear_cache', {method: 'POST'});
                        return await r.json();
                      },
                      get_temp_cache_stats: async () => {
                        const r = await fetch('/api/get_temp_cache_stats');
                        return await r.json();
                      },
                      download_update_asset: async (download_url) => {
                        const r = await fetch('/api/download_update_asset', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({download_url})
                        });
                        return await r.json();
                      },
                      launch_update_installer: async (file_path) => {
                        const r = await fetch('/api/launch_update_installer', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({file_path})
                        });
                        return await r.json();
                      },
                      get_playlist: async (url) => window.pywebview.api.load_playlist(url),
                      download_playlist: async (...args) => window.pywebview.api.start_download(...args),
                      download_track: async (t, f) => window.pywebview.api.start_download([t], f),
                      open_download_folder: async (folder) => window.pywebview.api.open_folder(folder)
                    }
                  };
                  // Poll for progress updates in browser mode
                  setInterval(async () => {
                    try {
                      const r = await fetch('/api/poll_events');
                      const events = await r.json();
                      events.forEach(e => {
                        if (window.handleBackendEvent) {
                          window.handleBackendEvent(e.event, e.data);
                        }
                      });
                    } catch(err){}
                  }, 800);
                  setTimeout(() => {
                    window.dispatchEvent(new Event('pywebviewready'));
                  }, 200);
                </script>
                """
                content = content.replace("</head>", shim + "</head>")
                encoded_html = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded_html)))
                self.end_headers()
                self._safe_write_body(encoded_html)

            elif parsed.path.startswith("/assets/") or "/assets/" in posixpath.normpath(unquote(parsed.path)):
                self._serve_asset(parsed.path)

            elif parsed.path == "/api/stream":
                qs = parse_qs(parsed.query)
                raw_path = (qs.get("path") or qs.get("file_path") or [""])[0]
                self._handle_audio_stream(raw_path)

            elif parsed.path == "/api/online_stream":
                stream_proxy_request(self, app_api, parsed.query, head_only=False)

            elif parsed.path == "/api/cover":
                cover_proxy_request(self, app_api, parsed.query, head_only=False)

            elif parsed.path == "/api/get_default_folder":
                folder = app_api.get_default_folder()
                self._send_json({"folder": folder})

            elif parsed.path == "/api/get_settings":
                res = app_api.get_settings()
                self._send_json(res)

            elif parsed.path == "/api/get_equalizer_settings":
                res = app_api.get_equalizer_settings()
                self._send_json(res)

            elif parsed.path == "/api/select_folder":
                folder = app_api.select_folder()
                self._send_json({"folder": folder})

            elif parsed.path == "/api/poll_events":
                # Drain event queue
                events = []
                while not event_queue.empty():
                    try:
                        events.append(event_queue.get_nowait())
                    except Exception:
                        break
                self._send_json(events)

            elif parsed.path == "/api/pause_download":
                self._send_json(app_api.pause_download())

            elif parsed.path == "/api/resume_download":
                self._send_json(app_api.resume_download())

            elif parsed.path == "/api/cancel_download":
                self._send_json(app_api.cancel_download())

            elif parsed.path == "/api/get_status":
                self._send_json(app_api.get_status())

            elif parsed.path == "/api/get_downloads":
                self._send_json(app_api.get_downloads())

            elif parsed.path == "/api/minimize_to_tray":
                self._send_json(app_api.minimize_to_tray())

            elif parsed.path == "/api/restore_from_tray":
                self._send_json(app_api.restore_from_tray())

            elif parsed.path == "/api/get_version_info":
                self._send_json(app_api.get_version_info())

            elif parsed.path == "/api/get_temp_cache_stats":
                self._send_json(app_api.get_temp_cache_stats())

            elif parsed.path == "/tailwind.bundle.css":
                bundle_path = os.path.join(current_dir, "gui", "tailwind.bundle.css")
                if os.path.isfile(bundle_path):
                    with open(bundle_path, "rb") as tf:
                        css_bytes = tf.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/css; charset=utf-8")
                    self.send_header("Content-Length", str(len(css_bytes)))
                    self.end_headers()
                    self._safe_write_body(css_bytes)
                else:
                    self._send_empty(404)

            elif parsed.path == "/favicon.ico":
                self._send_empty(204)

            else:
                self._send_empty(404)

        def do_HEAD(self):
            if not self._is_loopback_request():
                self._send_empty(403, close_conn=True)
                return
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif parsed.path == "/api/stream":
                qs = parse_qs(parsed.query)
                raw_path = (qs.get("path") or qs.get("file_path") or [""])[0]
                self._handle_audio_stream(raw_path, head_only=True)
            elif parsed.path == "/api/online_stream":
                stream_proxy_request(self, app_api, parsed.query, head_only=True)
            elif parsed.path == "/api/cover":
                cover_proxy_request(self, app_api, parsed.query, head_only=True)
            else:
                self._send_empty(404)

        def do_POST(self):
            if not self._is_loopback_request():
                self._send_json({"success": False, "error": "Forbidden cross-origin request"}, status_code=403)
                return
            parsed = urlparse(self.path)
            try:
                content_length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json({"success": False, "error": "Invalid Content-Length header"}, status_code=400)
                return
            if content_length < 0 or content_length > 64 * 1024 * 1024:
                self._send_json({"success": False, "error": "Invalid or oversized Content-Length"}, status_code=400 if content_length < 0 else 413)
                return

            body = self.rfile.read(content_length) if content_length > 0 else b""
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"success": False, "error": "Malformed JSON request body"}, status_code=400)
                return

            if not isinstance(payload, dict):
                self._send_json({"success": False, "error": "Request body must be a JSON object"}, status_code=400)
                return

            if parsed.path == "/api/load_playlist":
                res = app_api.load_playlist(payload.get("url", ""))
                self._send_json(res)

            elif parsed.path == "/api/open_folder":
                res = app_api.open_folder(payload.get("folder", ""))
                self._send_json({"success": res})

            elif parsed.path == "/api/validate_folder":
                res = app_api.validate_folder(payload.get("folder", ""))
                self._send_json(res)

            elif parsed.path == "/api/scan_duplicates":
                res = app_api.scan_duplicates(payload.get("tracks", []), payload.get("folder", ""))
                self._send_json(res)

            elif parsed.path == "/api/search_single_song":
                res = app_api.search_single_song(payload.get("query", ""))
                self._send_json(res)

            elif parsed.path == "/api/get_online_stream_url":
                res = app_api.get_online_stream_url(
                    payload.get("title", ""),
                    payload.get("artist", ""),
                    payload.get("track_id", ""),
                    payload.get("url", ""),
                    bool(payload.get("force_refresh", False)),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_audio_data":
                res = app_api.get_audio_data(payload.get("file_path", ""))
                self._send_json(res)

            elif parsed.path == "/api/get_local_stream_url":
                res = app_api.get_local_stream_url(payload.get("file_path", ""))
                self._send_json(res)

            elif parsed.path == "/api/get_proxy_base_url":
                res = app_api.get_proxy_base_url()
                self._send_json(res)

            elif parsed.path == "/api/start_download":
                res = app_api.start_download(
                    payload.get("tracks", []),
                    payload.get("folder", ""),
                    payload.get("title", "Music Playlist"),
                    payload.get("quality", "192"),
                    payload.get("filename_template", "title_artist"),
                    payload.get("embed_lyrics", True),
                    payload.get("save_lrc_file", True),
                    payload.get("concurrency", 2),
                    payload.get("embed_artwork", None),
                    payload.get("auto_skip_duplicates", None),
                )
                self._send_json(res)

            elif parsed.path == "/api/save_settings":
                res = app_api.save_settings(payload.get("settings", {}))
                self._send_json(res)

            elif parsed.path == "/api/save_equalizer_settings":
                res = app_api.save_equalizer_settings(payload.get("equalizer", payload))
                self._send_json(res)

            elif parsed.path == "/api/respond_duplicate":
                res = app_api.respond_duplicate(
                    decision=payload.get("decision", "skip"),
                    apply_to_all=bool(payload.get("apply_to_all", False))
                )
                self._send_json(res)

            elif parsed.path == "/api/check_for_updates":
                res = app_api.check_for_updates(payload.get("manual", False))
                self._send_json(res)

            elif parsed.path == "/api/open_release_page":
                res = app_api.open_release_page(payload.get("url", None))
                self._send_json(res)

            elif parsed.path == "/api/download_update_asset":
                res = app_api.download_update_asset(payload.get("download_url", ""))
                self._send_json(res)

            elif parsed.path == "/api/launch_update_installer":
                res = app_api.launch_update_installer(payload.get("file_path", ""), close_app=True)
                self._send_json(res)

            elif parsed.path == "/api/cancel_track":
                res = app_api.cancel_track(
                    payload.get("track_id", ""),
                    payload.get("title", ""),
                    payload.get("artist", "")
                )
                self._send_json(res)

            elif parsed.path == "/api/get_lyrics":
                res = app_api.get_lyrics(
                    payload.get("title", ""),
                    payload.get("artist", ""),
                    payload.get("duration_sec", None),
                    payload.get("file_path", None),
                    bool(payload.get("force_online", False)),
                )
                self._send_json(res)

            elif parsed.path == "/api/save_lyrics_offset":
                res = app_api.save_lyrics_offset(
                    file_path=payload.get("file_path", ""),
                    offset_sec=payload.get("offset_sec", 0.0),
                    synced_text=payload.get("synced_text", ""),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_library_tracks":
                res = app_api.get_library_tracks(payload.get("folder_path", ""))
                self._send_json(res)

            elif parsed.path == "/api/discover_music":
                res = app_api.discover_music(
                    payload.get("query", ""),
                    payload.get("category", "trending"),
                    payload.get("limit", 24),
                    payload.get("region", "us"),
                    bool(payload.get("force_refresh", False)),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_recommendations":
                res = app_api.get_recommendations(
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("exclude_titles", []),
                    payload.get("limit", 50),
                    payload.get("region", "us"),
                    payload.get("variation", 0),
                    payload.get("avoid_artists", []),
                    payload.get("artist_profiles", []),
                    payload.get("mix_mode", "balanced"),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_daily_mixes":
                res = app_api.get_daily_mixes(
                    payload.get("artist_profiles", []),
                    payload.get("exclude_titles", []),
                    payload.get("avoid_artists", []),
                    payload.get("limit_per_mix", 50),
                    payload.get("region", "us"),
                    payload.get("variation", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_fresh_radar":
                res = app_api.get_fresh_radar(
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("exclude_titles", []),
                    payload.get("played_keys", []),
                    payload.get("vault_keys", []),
                    payload.get("avoid_artists", []),
                    payload.get("limit", 45),
                    payload.get("region", "us"),
                    payload.get("variation", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_mood_mix":
                res = app_api.get_mood_mix(
                    payload.get("mood_key", "chill"),
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("exclude_titles", []),
                    payload.get("avoid_artists", []),
                    payload.get("limit", 50),
                    payload.get("region", "us"),
                    payload.get("variation", 0),
                    payload.get("artist_profiles", []),
                    payload.get("mix_mode", "balanced"),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_time_of_day_mix":
                res = app_api.get_time_of_day_mix(
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("exclude_titles", []),
                    payload.get("limit", 50),
                    payload.get("region", "us"),
                    payload.get("variation", 0),
                    payload.get("hour", None),
                    payload.get("avoid_artists", []),
                    payload.get("artist_profiles", []),
                    payload.get("mix_mode", "balanced"),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_song_radio":
                res = app_api.get_song_radio(
                    payload.get("seed_title", ""),
                    payload.get("seed_artist", ""),
                    payload.get("seed_genre", ""),
                    payload.get("exclude_titles", []),
                    payload.get("limit", 50),
                    payload.get("region", "us"),
                    payload.get("mode", "song"),
                    payload.get("avoid_artists", []),
                    payload.get("mix_mode", "balanced"),
                )
                self._send_json(res)

            elif parsed.path == "/api/generate_smart_playlist":
                res = app_api.generate_smart_playlist(
                    payload.get("prompt", ""),
                    payload.get("vibe_key", ""),
                    payload.get("mix_mode", "balanced"),
                    payload.get("limit", 35),
                    payload.get("region", "us"),
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("artist_profiles", []),
                    payload.get("exclude_titles", []),
                    payload.get("avoid_artists", []),
                    payload.get("local_tracks", None),
                    payload.get("variation", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/suggest_playlist_additions":
                res = app_api.suggest_playlist_additions(
                    payload.get("playlist_tracks", []),
                    payload.get("playlist_name", ""),
                    payload.get("limit", 12),
                    payload.get("region", "us"),
                    payload.get("exclude_titles", []),
                    payload.get("avoid_artists", []),
                    payload.get("local_tracks", None),
                    payload.get("variation", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_home_playlists":
                res = app_api.get_home_playlists(
                    payload.get("seed_artists", []),
                    payload.get("seed_genres", []),
                    payload.get("avoid_artists", []),
                    payload.get("region", "us"),
                    payload.get("local_tracks", None),
                    payload.get("variation", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/get_user_playlists":
                res = app_api.get_user_playlists()
                self._send_json(res)

            elif parsed.path == "/api/save_user_playlists":
                res = app_api.save_user_playlists(payload.get("playlists", []))
                self._send_json(res)

            elif parsed.path == "/api/save_lyric_card_png":
                res = app_api.save_lyric_card_png(
                    payload.get("data_url", ""),
                    payload.get("default_name", "BeatVault-Lyric-Card.png"),
                )
                self._send_json(res)

            elif parsed.path == "/api/toggle_pip_mode":
                res = app_api.toggle_pip_mode(payload.get("enable"))
                self._send_json(res)

            elif parsed.path == "/api/get_window_position":
                res = app_api.get_window_position()
                self._send_json(res)

            elif parsed.path == "/api/move_pip_window":
                res = app_api.move_pip_window(
                    payload.get("target_x", None),
                    payload.get("target_y", None),
                    payload.get("dx", 0),
                    payload.get("dy", 0),
                )
                self._send_json(res)

            elif parsed.path == "/api/nudge_window_repaint":
                res = app_api.nudge_window_repaint()
                self._send_json(res)

            elif parsed.path == "/api/clear_cache":
                res = app_api.clear_cache()
                self._send_json(res)

            elif parsed.path == "/favicon.ico":
                self._send_empty(204)

            else:
                self._send_empty(404)

        def _send_json(self, data, status_code: int = 200):
            encoded = json.dumps(data).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            allowed_origin = self._allowed_origin()
            if allowed_origin:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            self._safe_write_body(encoded)

    return RequestHandler


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    request_queue_size = 64
    daemon_threads = True


def run_browser_mode(port=8080):
    """
    Fallback server mode: runs a local server and opens the browser.
    Useful for testing or if WebView2 is missing.
    """
    app_api = AppAPI()
    event_queue: queue.Queue = queue.Queue(maxsize=1000)

    # Intercept pywebview send_event_to_frontend for browser mode
    def browser_event_sender(event_name, data):
        item = {"event": event_name, "data": data}
        try:
            event_queue.put_nowait(item)
        except queue.Full:
            try:
                event_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                event_queue.put_nowait(item)
            except queue.Full:
                pass

    app_api._send_event_to_frontend = browser_event_sender
    handler_cls = _create_browser_request_handler(app_api, event_queue)

    server = _ReuseThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    url = f"http://127.0.0.1:{port}"
    print(f"\n==========================================")
    print(f"  {APP_TITLE} v{__version__} (Browser Mode)")
    print(f"  Running at: {url}")
    print(f"==========================================\n")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
    finally:
        if app_api.current_worker and getattr(app_api.current_worker, "stats", {}).get("is_active"):
            app_api.cancel_download()
            worker_thread = getattr(app_api, "_worker_thread", None)
            if worker_thread and worker_thread.is_alive():
                worker_thread.join(timeout=2.0)
        server.server_close()
        app_api.close_stream_proxy()

def main():
    parser = argparse.ArgumentParser(description="BeatVault - Music & Lyrics Studio")
    parser.add_argument("--browser", action="store_true", help="Launch in default web browser instead of desktop window")
    parser.add_argument("--port", type=int, default=8080, help="Port for browser mode (default: 8080)")
    args = parser.parse_args()

    if args.browser:
        run_browser_mode(args.port)
    else:
        try:
            run_desktop_app()
        except Exception as e:
            logger.warning(f"Desktop GUI mode encountered an issue: {e}")
            logger.info("Falling back to browser mode...")
            run_browser_mode(args.port)

if __name__ == "__main__":
    main()
