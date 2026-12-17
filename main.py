import os
import sys
import logging
import argparse
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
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

from api import AppAPI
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
        background_color="#0f1115"
    )

    app_api.set_window(window)

    # Start non-blocking background update check
    app_api.start_background_update_check(delay_seconds=2.5)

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
        media_keys.stop()
        tray.stop()

def run_browser_mode(port=8080):
    """
    Fallback server mode: runs a local server and opens the browser.
    Useful for testing or if WebView2 is missing.
    """
    import json
    from urllib.parse import urlparse, parse_qs
    from http.server import BaseHTTPRequestHandler

    app_api = AppAPI()

    class RequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass  # suppress default log spam

        def do_GET(self):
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
                      get_audio_data: async (file_path) => {
                        const r = await fetch('/api/get_audio_data', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({file_path})
                        });
                        return await r.json();
                      },
                      resolve_track_stream: async (track) => {
                        const r = await fetch('/api/resolve_track_stream', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({track})
                        });
                        return await r.json();
                      },
                      get_stream_url: async (track) => {
                        const r = await fetch('/api/resolve_track_stream', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({track})
                        });
                        return await r.json();
                      },
                      start_download: async (tracks, folder, title, quality, filename_template, embed_lyrics, save_lrc_file, concurrency, embed_artwork) => {
                        const r = await fetch('/api/start_download', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({tracks, folder, title, quality, filename_template, embed_lyrics, save_lrc_file, concurrency, embed_artwork})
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
                      get_lyrics: async (title = '', artist = '', duration_sec = null, file_path = null) => {
                        const r = await fetch('/api/get_lyrics', {
                          method: 'POST',
                          headers: {'Content-Type': 'application/json'},
                          body: JSON.stringify({title, artist, duration_sec, file_path})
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
                      clear_cache: async () => {
                        const r = await fetch('/api/clear_cache', {method: 'POST'});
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
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(content.encode("utf-8"))

            elif parsed.path == "/api/get_default_folder":
                folder = app_api.get_default_folder()
                self._send_json({"folder": folder})

            elif parsed.path == "/api/get_settings":
                res = app_api.get_settings()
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

            elif parsed.path == "/api/minimize_to_tray":
                self._send_json(app_api.minimize_to_tray())

            elif parsed.path == "/api/restore_from_tray":
                self._send_json(app_api.restore_from_tray())

            elif parsed.path == "/api/get_version_info":
                self._send_json(app_api.get_version_info())

            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            parsed = urlparse(self.path)
            content_length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(content_length) if content_length > 0 else b""
            payload = json.loads(body.decode("utf-8")) if body else {}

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

            elif parsed.path == "/api/get_audio_data":
                res = app_api.get_audio_data(payload.get("file_path", ""))
                self._send_json(res)

            elif parsed.path in ("/api/resolve_track_stream", "/api/get_stream_url"):
                res = app_api.resolve_track_stream(payload.get("track", payload))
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
                    payload.get("embed_artwork", None)
                )
                self._send_json(res)

            elif parsed.path == "/api/save_settings":
                res = app_api.save_settings(payload.get("settings", {}))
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
                res = app_api.launch_update_installer(payload.get("file_path", ""), close_app=False)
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
                    payload.get("file_path", None)
                )
                self._send_json(res)

            elif parsed.path == "/api/get_library_tracks":
                res = app_api.get_library_tracks(payload.get("folder_path", ""))
                self._send_json(res)

            elif parsed.path == "/api/clear_cache":
                res = app_api.clear_cache()
                self._send_json(res)

            else:
                self.send_response(404)
                self.end_headers()

        def _send_json(self, data):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode("utf-8"))

    import queue
    event_queue = queue.Queue()

    # Intercept pywebview send_event_to_frontend for browser mode
    def browser_event_sender(event_name, data):
        event_queue.put({"event": event_name, "data": data})

    app_api._send_event_to_frontend = browser_event_sender
    app_api.start_background_update_check(delay_seconds=2.5)

    server = ThreadingHTTPServer(("127.0.0.1", port), RequestHandler)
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
