import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ANDROID_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PYTHON_SRC_DIR = os.path.join(ANDROID_DIR, "app", "src", "main", "python")
MOBILE_GUI_DIR = os.path.join(ANDROID_DIR, "app", "src", "main", "assets", "mobile_gui")

if PYTHON_SRC_DIR not in sys.path:
    sys.path.insert(0, PYTHON_SRC_DIR)

import ffmpeg_bridge  # noqa: E402
import mobile_server_bridge  # noqa: E402
from android_api import AndroidAppAPI  # noqa: E402
from downloader import DownloadWorker  # noqa: E402
from mobile_server_bridge import BeatVaultLocalRouter, _guess_mime  # noqa: E402
from updater import UpdateChecker  # noqa: E402


class _TestLocalHttpHarness:
    """Test-only HTTP wrapper around BeatVaultLocalRouter (never packaged in APK)."""

    def __init__(self, api: AndroidAppAPI, static_root: str = "", port: int = 0):
        self.router = BeatVaultLocalRouter(api=api, static_root=static_root)
        self.preferred_port = port
        self.httpd = None
        self.bound_port = 0

    def start(self) -> int:
        router = self.router

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _send_json(self, data, status=200):
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/stream":
                    resolved = router.resolve_readable_path(qs.get("path", [""])[0])
                    if not resolved or not os.path.isfile(resolved):
                        self._send_json({"success": False, "error": "Audio file not found"}, status=404)
                        return
                    file_size = os.path.getsize(resolved)
                    status, start, end = router.parse_byte_range(self.headers.get("Range", ""), file_size)
                    if status == 416:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    length = (end - start) + 1
                    self.send_response(status)
                    self.send_header("Content-Type", _guess_mime(resolved))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    if status == 206:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.end_headers()
                    with open(resolved, "rb") as f:
                        f.seek(start)
                        self.wfile.write(f.read(length))
                    return
                if parsed.path == "/api/cover":
                    status, mime, payload = router.get_cover_payload(qs.get("path", [""])[0])
                    self.send_response(status)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    if payload:
                        self.wfile.write(payload)
                    return
                if parsed.path.startswith("/api/"):
                    status, data = router.dispatch_api("GET", self.path)
                    self._send_json(data, status=status)
                    return
                rel = "index.html" if parsed.path in ("", "/") else parsed.path.lstrip("/")
                data = router.read_static(rel)
                if data is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", _guess_mime(rel))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                status, data = router.dispatch_api("POST", self.path, body)
                self._send_json(data, status=status)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.preferred_port), Handler)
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


# Minimal valid 1x1 transparent PNG
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00"
    b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def make_minimal_mp3_bytes() -> bytes:
    # Valid MPEG-1 Layer III 128kbps 44.1kHz frame (417 bytes) repeated 4x
    frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    return frame * 4


def make_minimal_flac_bytes() -> bytes:
    # fLaC marker + last-metadata-block STREAMINFO (34 bytes):
    # min_block=4096, max_block=4096, sample_rate=44100, channels=2, bps=16, total_samples=44100
    block_header = bytes([0x80, 0x00, 0x00, 0x22])
    streaminfo = bytearray(34)
    struct.pack_into(">HH", streaminfo, 0, 4096, 4096)
    # 20-bit sr=44100, 3-bit ch-1=1, 5-bit bps-1=15, 36-bit samples=44100
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    struct.pack_into(">Q", streaminfo, 10, packed)
    return b"fLaC" + block_header + bytes(streaminfo)


class TestBeatVaultAndroidBackend(unittest.TestCase):
    def setUp(self):
        self.temp_root = tempfile.mkdtemp(prefix="bv_android_test_")
        self.files_dir = os.path.join(self.temp_root, "files")
        self.music_dir = os.path.join(self.temp_root, "Music", "BeatVault")
        os.makedirs(self.files_dir, exist_ok=True)
        os.makedirs(self.music_dir, exist_ok=True)

    def tearDown(self):
        ffmpeg_bridge.register_android_host(None)
        ffmpeg_bridge.set_android_ffmpeg_runner(None)
        ffmpeg_bridge.set_android_ffmpeg_canceller(None)
        ffmpeg_bridge.set_android_mediastore_exporter(None)
        ffmpeg_bridge.set_android_mediastore_deleter(None)
        ffmpeg_bridge.set_android_saf_handlers()
        ffmpeg_bridge.set_android_foreground_notifier(None)
        ffmpeg_bridge.set_android_asset_reader(None)
        ffmpeg_bridge.set_android_connectivity_checker(None)
        ffmpeg_bridge._mediastore_querier = None
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def test_settings_persistence_and_clamping_across_restart(self):
        api1 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        initial = api1.get_settings()
        self.assertTrue(initial["success"])
        self.assertEqual(initial["app_version"], "1.8.5")
        self.assertEqual(initial["settings"]["target_quality"], "mp3")
        self.assertEqual(initial["settings"]["audio_quality"], "192")
        self.assertTrue(initial["settings"]["save_lrc_file"])
        self.assertEqual(initial["settings"]["theme_accent"], "green")

        saved = api1.save_settings({
            "themeAccent": "cyan",
            "embedLyrics": False,
            "saveLrcFile": False,
            "targetQuality": "flac",
            "audioQuality": "320",
            "concurrency": 99,
            "wifiOnly": True,
            "exportPublicMusic": False,
            "customTreeUri": "content://tree/custom",
        })
        self.assertTrue(saved["success"])

        # Re-instantiate API cleanly (simulating Android process restart)
        api2 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        reloaded = api2.get_settings()["settings"]
        self.assertEqual(reloaded["theme_accent"], "cyan")
        self.assertEqual(reloaded["themeAccent"], "cyan")
        self.assertFalse(reloaded["embed_lyrics"])
        self.assertFalse(reloaded["save_lrc_file"])
        self.assertFalse(reloaded["saveLrcFile"])
        self.assertEqual(reloaded["target_quality"], "flac")
        self.assertEqual(reloaded["audio_quality"], "320")
        self.assertEqual(reloaded["concurrency"], 4)
        self.assertTrue(reloaded["wifi_only"])

        # Reset defaults restores clean factory settings without removing saved files
        reset_res = api2.reset_settings()
        self.assertTrue(reset_res["success"])
        reset_s = api2.get_settings()["settings"]
        self.assertEqual(reset_s["theme_accent"], "green")
        self.assertEqual(reset_s["target_quality"], "mp3")
        self.assertEqual(reset_s["audio_quality"], "192")
        self.assertEqual(reset_s["concurrency"], 2)
        self.assertTrue(reset_s["embed_lyrics"])
        self.assertTrue(reset_s["save_lrc_file"])
        self.assertTrue(reset_s["export_public_music"])
        self.assertEqual(reset_s["custom_tree_uri"], "")
        self.assertEqual(reset_s["public_subfolder"], "BeatVault")

    def test_wifi_only_blocks_cellular_downloads(self):
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        api.save_settings({"wifi_only": True})
        ffmpeg_bridge.set_android_connectivity_checker(
            lambda: {"connected": True, "is_wifi": False, "is_metered": True}
        )
        res = api.start_download(tracks=[{"id": "1", "title": "Song", "artist": "Artist"}])
        self.assertFalse(res["success"])
        self.assertIn("Wi-Fi", res["error"])

    def test_download_worker_mp3_and_flac_jni_tagging_and_mediastore(self):
        exported = []
        ffmpeg_calls = []

        def fake_jni_ffmpeg(in_path, out_path, codec, bitrate):
            ffmpeg_calls.append((codec, bitrate))
            payload = make_minimal_flac_bytes() if codec == "flac" else make_minimal_mp3_bytes()
            with open(out_path, "wb") as f:
                f.write(payload)
            return True

        def fake_mediastore(path, title, artist, album):
            exported.append((os.path.basename(path), title, artist, album))
            return f"content://media/external/audio/media/{len(exported)}"

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_ffmpeg)
        ffmpeg_bridge.set_android_mediastore_exporter(fake_mediastore)

        class FakeYDL:
            def __init__(self, opts):
                self.tmpl = opts["outtmpl"]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, query, download=True):
                raw_path = self.tmpl.replace("%(ext)s", "webm")
                with open(raw_path, "wb") as f:
                    f.write(b"FAKE_RAW_AUDIO_STREAM")
                return {"title": query, "duration": 180, "thumbnail": "https://example.com/art.png"}

        mp3_track = {"id": "t1", "index": 1, "title": "Night Drive", "artist": "Neon Pulse", "duration_ms": 180000}
        flac_track = {"id": "t2", "index": 2, "title": "Crystal Echo", "artist": "Aurora Lab", "duration_ms": 200000}

        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=(MINIMAL_PNG, "image/png")), \
             patch("downloader.LyricsService.embed_lyrics_to_mp3", return_value=True), \
             patch("downloader.LyricsService.fetch_lyrics", return_value={"synced": "[00:01.00]Hello", "plain": "Hello", "source": "Test"}):

            w_mp3 = DownloadWorker(
                tracks=[mp3_track],
                destination_folder=self.music_dir,
                playlist_title="Synthwave",
                audio_quality="192",
                embed_lyrics=True,
                save_lrc_file=True,
                embed_artwork=True,
                export_public_music=True,
            )
            w_mp3.run()

            w_flac = DownloadWorker(
                tracks=[flac_track],
                destination_folder=self.music_dir,
                playlist_title="Lossless Mix",
                audio_quality="flac",
                embed_lyrics=True,
                save_lrc_file=True,
                embed_artwork=True,
                export_public_music=True,
            )
            w_flac.run()

        self.assertEqual(ffmpeg_calls, [("mp3", "192"), ("flac", "320")])
        self.assertEqual(len(exported), 2)
        self.assertEqual(w_mp3.stats["completed"], 1)
        self.assertEqual(w_flac.stats["completed"], 1)

        mp3_out = mp3_track["destination_file"]
        flac_out = flac_track["destination_file"]
        self.assertTrue(os.path.isfile(mp3_out))
        self.assertTrue(os.path.isfile(flac_out))
        self.assertTrue(os.path.isfile(os.path.splitext(flac_out)[0] + ".lrc"))

        cover_mp3 = AndroidAppAPI.extract_embedded_cover_bytes(mp3_out)
        cover_flac = AndroidAppAPI.extract_embedded_cover_bytes(flac_out)
        self.assertEqual(cover_mp3, (MINIMAL_PNG, "image/png"))
        self.assertEqual(cover_flac, (MINIMAL_PNG, "image/png"))

    def test_http_server_routes_cover_and_range_streaming(self):
        # Create real tagged MP3 in vault
        mp3_path = os.path.join(self.music_dir, "Midnight Signal - Synth Runner.mp3")
        with open(mp3_path, "wb") as f:
            f.write(make_minimal_mp3_bytes())

        from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Midnight Signal"))
        tags.add(TPE1(encoding=3, text="Synth Runner"))
        tags.add(TALB(encoding=3, text="Neon Drive"))
        tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=MINIMAL_PNG))
        tags.save(mp3_path, v2_version=3)

        lrc_path = os.path.splitext(mp3_path)[0] + ".lrc"
        with open(lrc_path, "w", encoding="utf-8") as lf:
            lf.write("[00:02.00]Running through the night\n")

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        srv = _TestLocalHttpHarness(api=api, static_root=MOBILE_GUI_DIR, port=0)
        port = srv.start()
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        try:
            # 1. Health & HTML UI serve
            with urllib.request.urlopen(f"{base}/api/health") as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["version"], "1.8.5")

            with urllib.request.urlopen(f"{base}/index.html") as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("BeatVault Android", html)

            # 2. Library scan + stats
            with urllib.request.urlopen(f"{base}/api/get_library_tracks") as resp:
                lib = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(lib["success"])
                self.assertEqual(len(lib["tracks"]), 1)
                trk = lib["tracks"][0]
                self.assertEqual(trk["title"], "Midnight Signal")
                self.assertEqual(trk["artist"], "Synth Runner")
                self.assertTrue(trk["has_lrc"])

            # 3. Embedded Cover extraction
            q_path = urllib.parse.quote(mp3_path, safe="")
            with urllib.request.urlopen(f"{base}/api/cover?path={q_path}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                self.assertEqual(resp.read(), MINIMAL_PNG)

            # 4. Byte-range (206 Partial Content) streaming & 416 handling
            req_range = urllib.request.Request(
                f"{base}/api/stream?path={q_path}",
                headers={"Range": "bytes=0-255"},
            )
            with urllib.request.urlopen(req_range) as resp:
                self.assertEqual(resp.status, 206)
                part = resp.read()
                self.assertEqual(len(part), 256)
                with open(mp3_path, "rb") as f:
                    self.assertEqual(part, f.read(256))

            req_oob = urllib.request.Request(
                f"{base}/api/stream?path={q_path}",
                headers={"Range": "bytes=999999-"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_oob)
            self.assertEqual(ctx.exception.code, 416)

            # 5. Path traversal rejection outside music sandbox
            outside_path = urllib.parse.quote(os.path.join(self.files_dir, "settings.json"), safe="")
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(f"{base}/api/stream?path={outside_path}")
            self.assertEqual(ctx2.exception.code, 404)

            # 6. Delete inside vault removes both audio + .lrc
            del_req = urllib.request.Request(
                f"{base}/api/delete_library_track",
                data=json.dumps({"file_path": mp3_path}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(del_req) as resp:
                del_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(del_res["success"])
            self.assertFalse(os.path.exists(mp3_path))
            self.assertFalse(os.path.exists(lrc_path))
        finally:
            srv.stop()

    def test_custom_saf_folder_export_scan_duplicates_stream_and_delete(self):
        chosen_dir = os.path.join(self.temp_root, "PhoneCustom", "HindiHits")
        os.makedirs(chosen_dir, exist_ok=True)
        tree_uri = "content://com.android.externalstorage.documents/tree/primary%3ADownload%2FHindiHits"
        uri_to_disk = {}

        def fake_export(local_path, title="", artist="", album="", tree_uri_arg="", subfolder=""):
            if tree_uri_arg != tree_uri:
                return None
            fname = os.path.basename(local_path)
            dest = os.path.join(chosen_dir, fname)
            shutil.copy2(local_path, dest)
            doc_uri = f"{tree_uri}/document/{urllib.parse.quote(fname, safe='')}"
            uri_to_disk[doc_uri] = dest
            return doc_uri

        def fake_companion(local_path, tree_uri_arg, mime_type):
            return fake_export(local_path, tree_uri_arg=tree_uri_arg)

        def fake_list_saf(t_uri):
            if t_uri != tree_uri or not os.path.isdir(chosen_dir):
                return []
            audio_exts = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
            lrcs = {}
            out = []
            for name in sorted(os.listdir(chosen_dir)):
                stem, ext = os.path.splitext(name)
                if ext.lower() == ".lrc":
                    doc_uri = f"{tree_uri}/document/{urllib.parse.quote(name, safe='')}"
                    uri_to_disk[doc_uri] = os.path.join(chosen_dir, name)
                    lrcs[stem.lower()] = doc_uri
            for name in sorted(os.listdir(chosen_dir)):
                stem, ext = os.path.splitext(name)
                if ext.lower() in audio_exts:
                    full = os.path.join(chosen_dir, name)
                    doc_uri = f"{tree_uri}/document/{urllib.parse.quote(name, safe='')}"
                    uri_to_disk[doc_uri] = full
                    st = os.stat(full)
                    lrc_u = lrcs.get(stem.lower(), "")
                    out.append({
                        "uri": doc_uri,
                        "name": name,
                        "mime_type": "audio/mpeg",
                        "size_bytes": st.st_size,
                        "last_modified_ms": int(st.st_mtime * 1000),
                        "has_lrc": bool(lrc_u),
                        "lrc_uri": lrc_u,
                    })
            return out

        def fake_copy_saf(doc_uri, dest_path):
            src = uri_to_disk.get(doc_uri)
            if not src or not os.path.isfile(src):
                return False
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            shutil.copy2(src, dest_path)
            return True

        def fake_delete_saf(audio_uri, lrc_uri=""):
            removed = False
            for u in (audio_uri, lrc_uri):
                if u and u in uri_to_disk and os.path.exists(uri_to_disk[u]):
                    os.remove(uri_to_disk[u])
                    removed = True
            return removed

        def fake_jni_ffmpeg(in_path, out_path, codec, bitrate):
            with open(out_path, "wb") as f:
                f.write(make_minimal_mp3_bytes())
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_ffmpeg)
        ffmpeg_bridge.set_android_mediastore_exporter(fake_export)
        ffmpeg_bridge.set_android_saf_handlers(
            list_fn=fake_list_saf,
            copy_fn=fake_copy_saf,
            delete_fn=fake_delete_saf,
            companion_fn=fake_companion,
        )

        class FakeYDL:
            def __init__(self, opts):
                self.tmpl = opts["outtmpl"]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, query, download=True):
                raw_path = self.tmpl.replace("%(ext)s", "webm")
                with open(raw_path, "wb") as f:
                    f.write(b"RAW_AUDIO")
                return {"title": query, "duration": 190}

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        sel = api.apply_android_folder_selection(tree_uri, "Internal Storage/Download/HindiHits")
        self.assertTrue(sel["success"])
        self.assertEqual(sel["settings"]["custom_tree_uri"], tree_uri)
        self.assertEqual(sel["settings"]["destination_display"], "Internal Storage/Download/HindiHits")

        def fake_embed_lyrics(p, *a, **kw):
            with open(os.path.splitext(p)[0] + ".lrc", "w", encoding="utf-8") as lf:
                lf.write("[00:05.00]Roshni\n")
            return True

        trk = {"id": "saf1", "index": 1, "title": "Kesariya Horizon", "artist": "Arijit Demo", "duration_ms": 190000}
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=(MINIMAL_PNG, "image/png")), \
             patch("downloader.LyricsService.fetch_lyrics", return_value={"synced": "[00:05.00]Roshni", "plain": "Roshni", "source": "Test"}), \
             patch("downloader.LyricsService.embed_lyrics_to_mp3", side_effect=fake_embed_lyrics):
            res = api.start_download([trk], playlist_title="Hindi Hits")
            self.assertTrue(res["success"])
            api._worker_thread.join(timeout=10)

        # Saved directly into user's chosen phone folder without keeping duplicate internal copy
        self.assertEqual(os.listdir(self.music_dir), [])
        saved_files = sorted(os.listdir(chosen_dir))
        self.assertEqual(saved_files, ["Kesariya Horizon - Arijit Demo.lrc", "Kesariya Horizon - Arijit Demo.mp3"])
        self.assertTrue(str(trk.get("destination_file", "")).startswith(tree_uri))

        # Duplicate detector sees existing track inside custom SAF folder
        dups = api.scan_duplicates([{"id": "dup_chk", "title": "Kesariya Horizon", "artist": "Arijit Demo"}])
        self.assertEqual(dups["duplicate_count"], 1)

        # HTTP server streams audio, extracts cover, fetches lyrics, and deletes cleanly from SAF folder
        srv = _TestLocalHttpHarness(api=api, static_root=MOBILE_GUI_DIR, port=0)
        port = srv.start()
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/get_library_tracks") as resp:
                lib = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(lib["destination_display"], "Internal Storage/Download/HindiHits")
                self.assertEqual(len(lib["tracks"]), 1)
                saf_item = lib["tracks"][0]
                self.assertTrue(saf_item["is_saf"])
                self.assertTrue(saf_item["has_lrc"])

            with urllib.request.urlopen(f"{base}{saf_item['cover_url']}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), MINIMAL_PNG)

            req_range = urllib.request.Request(f"{base}{saf_item['stream_url']}", headers={"Range": "bytes=0-127"})
            with urllib.request.urlopen(req_range) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(len(resp.read()), 128)

            lyr_req = urllib.request.Request(
                f"{base}/api/get_lyrics",
                data=json.dumps({"title": "Kesariya Horizon", "artist": "Arijit Demo", "file_path": saf_item["file_path"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(lyr_req) as resp:
                lyr = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(lyr["success"])
                self.assertIn("Roshni", lyr["lyrics"]["synced"])

            del_req = urllib.request.Request(
                f"{base}/api/delete_library_track",
                data=json.dumps({"file_path": saf_item["file_path"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(del_req) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["success"])
            self.assertEqual(os.listdir(chosen_dir), [])

            # Reset location via /api/set_storage_location
            loc_req = urllib.request.Request(
                f"{base}/api/set_storage_location",
                data=json.dumps({"public_subfolder": "Workout Mix"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(loc_req) as resp:
                loc_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(loc_res["success"])
                self.assertEqual(loc_res["settings"]["custom_tree_uri"], "")
                self.assertEqual(loc_res["settings"]["destination_display"], "Music/Workout Mix")
        finally:
            srv.stop()

    def test_updater_prioritizes_apk_and_parses_android_tags(self):
        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        payload_with_apk = {
            "tag_name": "android-v1.8.0",
            "name": "BeatVault v1.8.0",
            "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.8.0",
            "body": "Android background playback + MediaSession",
            "published_at": "2026-12-12T00:00:00Z",
            "assets": [
                {
                    "name": "BeatVault_Setup.exe",
                    "size": 50000000,
                    "browser_download_url": "https://example.com/BeatVault_Setup.exe",
                    "download_count": 10,
                },
                {
                    "name": "BeatVault-v1.8.0-android-debug.apk",
                    "size": 33000000,
                    "browser_download_url": "https://example.com/BeatVault-v1.8.0-android-debug.apk",
                    "download_count": 5,
                },
                {
                    "name": "BeatVault-Android-v1.8.0.apk",
                    "size": 32000000,
                    "browser_download_url": "https://example.com/BeatVault-Android-v1.8.0.apk",
                    "download_count": 25,
                },
            ],
        }
        with patch("updater.requests.get", return_value=FakeResp(200, payload_with_apk)):
            res = UpdateChecker(current_version="1.7.0").check_for_updates()
            self.assertTrue(res["success"])
            self.assertTrue(res["update_available"])
            self.assertEqual(res["latest_version"], "1.8.0")
            self.assertEqual(res["apk_download_url"], "https://example.com/BeatVault-Android-v1.8.0.apk")
            self.assertEqual(res["download_url"], res["apk_download_url"])

        payload_no_apk = {
            "tag_name": "v1.7.0",
            "name": "BeatVault v1.7.0",
            "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.7.0",
            "assets": [
                {
                    "name": "BeatVault_Setup.exe",
                    "size": 50000000,
                    "browser_download_url": "https://example.com/BeatVault_Setup.exe",
                    "download_count": 5,
                }
            ],
        }
        with patch("updater.requests.get", return_value=FakeResp(200, payload_no_apk)):
            res2 = UpdateChecker(current_version="1.7.0").check_for_updates()
            self.assertTrue(res2["success"])
            self.assertFalse(res2["update_available"])
            self.assertEqual(res2["apk_download_url"], "")
            self.assertEqual(res2["download_url"], "https://example.com/BeatVault_Setup.exe")

        mixed_releases = [
            {
                "tag_name": "v1.9.0",
                "name": "BeatVault v1.9.0 Windows",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.9.0",
                "assets": [
                    {
                        "name": "BeatVault-Setup.exe",
                        "size": 75000000,
                        "browser_download_url": "https://example.com/BeatVault-Setup.exe",
                        "download_count": 5,
                    }
                ],
            },
            payload_with_apk,
        ]
        with patch("updater.requests.get", return_value=FakeResp(200, mixed_releases)):
            res3 = UpdateChecker(current_version="1.7.0").check_for_updates()
            self.assertTrue(res3["success"])
            self.assertTrue(res3["update_available"])
            self.assertEqual(res3["release_tag"], "android-v1.8.0")
            self.assertEqual(res3["latest_version"], "1.8.0")
            self.assertEqual(res3["apk_download_url"], "https://example.com/BeatVault-Android-v1.8.0.apk")

    def test_cancel_invokes_ffmpeg_canceller_and_mediastore_delete_sync(self):
        cancel_calls = []
        ms_delete_calls = []
        ffmpeg_bridge.set_android_ffmpeg_canceller(lambda: cancel_calls.append(True))
        ffmpeg_bridge.set_android_mediastore_deleter(
            lambda fn, sub, uri: (ms_delete_calls.append((fn, sub, uri)) or True)
        )

        worker = DownloadWorker(
            tracks=[{"id": "c1", "title": "Song", "artist": "Artist"}],
            destination_folder=self.music_dir,
        )
        worker.cancel()
        self.assertTrue(worker.stats["is_cancelled"])
        self.assertEqual(cancel_calls, [True])

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        mp3_path = os.path.join(self.music_dir, "Song - Artist.mp3")
        lrc_path = os.path.join(self.music_dir, "Song - Artist.lrc")
        with open(mp3_path, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        with open(lrc_path, "w", encoding="utf-8") as f:
            f.write("[00:01.00]Line\n")
        with api._meta_lock:
            api._save_json_cache(
                "mediastore_uri_map.json",
                {
                    "Song - Artist.mp3": {
                        "uri": "content://media/external/audio/media/999",
                        "subfolder": "BeatVault",
                    }
                },
            )

        del_res = api.delete_library_track(mp3_path)
        self.assertTrue(del_res["success"])
        self.assertFalse(os.path.exists(mp3_path))
        self.assertFalse(os.path.exists(lrc_path))
        self.assertEqual(
            ms_delete_calls,
            [("Song - Artist.mp3", "BeatVault", "content://media/external/audio/media/999")],
        )

    def test_saf_meta_cache_provides_duration_and_album_before_materialization(self):
        chosen_dir = os.path.join(self.temp_root, "CustomSafCache")
        os.makedirs(chosen_dir, exist_ok=True)
        tree_uri = "content://com.android.externalstorage.documents/tree/primary%3ACustomSafCache"
        uri_to_disk = {}

        def make_two_sec_flac():
            block_header = bytes([0x80, 0x00, 0x00, 0x22])
            streaminfo = bytearray(34)
            struct.pack_into(">HH", streaminfo, 0, 4096, 4096)
            packed = (44100 << 44) | (1 << 41) | (15 << 36) | 88200
            struct.pack_into(">Q", streaminfo, 10, packed)
            return b"fLaC" + block_header + bytes(streaminfo)

        def fake_export(local_path, title="", artist="", album="", tree_uri="", subfolder="BeatVault"):
            fname = os.path.basename(local_path)
            dest = os.path.join(chosen_dir, fname)
            shutil.copy2(local_path, dest)
            doc_uri = f"{tree_uri}/document/{urllib.parse.quote(fname, safe='')}"
            uri_to_disk[doc_uri] = dest
            return doc_uri

        def fake_list_saf(t_uri):
            out = []
            for name in sorted(os.listdir(chosen_dir)):
                if name.endswith(".flac"):
                    full = os.path.join(chosen_dir, name)
                    doc_uri = f"{t_uri}/document/{urllib.parse.quote(name, safe='')}"
                    uri_to_disk[doc_uri] = full
                    st = os.stat(full)
                    out.append({
                        "uri": doc_uri,
                        "name": name,
                        "mime_type": "audio/flac",
                        "size_bytes": st.st_size,
                        "last_modified_ms": int(st.st_mtime * 1000),
                        "has_lrc": False,
                        "lrc_uri": "",
                    })
            return out

        def fake_jni_ffmpeg(in_path, out_path, codec, bitrate):
            with open(out_path, "wb") as f:
                f.write(make_two_sec_flac())
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_ffmpeg)
        ffmpeg_bridge.set_android_mediastore_exporter(fake_export)
        ffmpeg_bridge.set_android_saf_handlers(list_fn=fake_list_saf)

        class FakeYDL:
            def __init__(self, opts):
                self.tmpl = opts["outtmpl"]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, query, download=True):
                raw_path = self.tmpl.replace("%(ext)s", "webm")
                with open(raw_path, "wb") as f:
                    f.write(b"RAW_AUDIO")
                return {"title": query, "duration": 2}

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        api.apply_android_folder_selection(tree_uri, "Internal Storage/CustomSafCache")

        trk = {"id": "saf_cache_1", "index": 1, "title": "Pulse Two", "artist": "Synth Demo", "duration_ms": 2000}
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value=None):
            res = api.start_download([trk], playlist_title="Cache Test Album", audio_quality="flac")
            self.assertTrue(res["success"])
            api._worker_thread.join(timeout=10)

        cache_json = os.path.join(self.files_dir, "cache", "saf_meta_cache.json")
        self.assertTrue(os.path.isfile(cache_json))
        saf_cache_dir = os.path.join(self.files_dir, "cache", "saf_cache")
        self.assertEqual(os.listdir(saf_cache_dir) if os.path.isdir(saf_cache_dir) else [], [])

        lib = api.get_library_tracks()
        self.assertTrue(lib["success"])
        self.assertEqual(len(lib["tracks"]), 1)
        item = lib["tracks"][0]
        self.assertEqual(item["duration_sec"], 2)
        self.assertEqual(item["duration"], "0:02")
        self.assertEqual(item["album"], "Cache Test Album")
        self.assertTrue(item["isFlac"])

    def test_play_protect_compliance_and_legacy_apk_cache_purge(self):
        legacy_dir = os.path.join(self.files_dir, "cache", "updates")
        os.makedirs(legacy_dir, exist_ok=True)
        stale_apk = os.path.join(legacy_dir, "BeatVault-v1.7.0-android-debug.apk")
        with open(stale_apk, "wb") as f:
            f.write(b"PK\x03\x04STALE")

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        self.assertFalse(os.path.exists(stale_apk))
        self.assertFalse(os.path.isdir(legacy_dir))
        self.assertFalse(hasattr(api, "download_app_update"))

        srv = _TestLocalHttpHarness(api=api, static_root=MOBILE_GUI_DIR, port=0)
        port = srv.start()
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                req = urllib.request.Request(
                    f"{base}/api/download_app_update",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.stop()

        # Verify in-process Chaquopy router functions directly (no TCP server in APK)
        mobile_server_bridge._api_instance = None
        mobile_server_bridge._router_instance = None
        self.assertTrue(mobile_server_bridge.init_backend(self.files_dir, self.music_dir, MOBILE_GUI_DIR))
        health = json.loads(mobile_server_bridge.dispatch_api_json("GET", "/api/health"))
        self.assertTrue(health["ok"])
        self.assertEqual(health["transport"], "in-process-https")
        self.assertEqual(health["port"], 0)

        st_404, body_404 = mobile_server_bridge.get_router().dispatch_api("POST", "/api/download_app_update", "{}")
        self.assertEqual(st_404, 404)
        self.assertFalse(body_404["success"])
        self.assertEqual(mobile_server_bridge.resolve_stream_path(os.path.join(self.files_dir, "settings.json")), "")
        self.assertEqual(json.loads(mobile_server_bridge.get_cover_payload_json("")), {"found": False})
        self.assertEqual(BeatVaultLocalRouter.parse_byte_range("bytes=0-15", 100), (206, 0, 15))
        self.assertEqual(BeatVaultLocalRouter.parse_byte_range("bytes=-10", 100), (206, 90, 99))
        self.assertEqual(BeatVaultLocalRouter.parse_byte_range("bytes=500-", 100), (416, 0, -1))
        self.assertEqual(BeatVaultLocalRouter.parse_byte_range("", 100), (200, 0, 99))

        android_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        def _read_text(*parts):
            with open(os.path.join(android_root, *parts), encoding="utf-8") as fh:
                return fh.read()

        manifest = _read_text("app", "src", "main", "AndroidManifest.xml")
        for forbidden_perm in (
            "REQUEST_INSTALL_PACKAGES",
            "READ_MEDIA_AUDIO",
            "<queries",
            "com.beatvault.android.debug",
            'usesCleartextTraffic="true"',
        ):
            self.assertNotIn(forbidden_perm, manifest)
        self.assertIn('allowBackup="false"', manifest)
        self.assertIn('READ_EXTERNAL_STORAGE" android:maxSdkVersion="28"', manifest)
        self.assertIn('WRITE_EXTERNAL_STORAGE" android:maxSdkVersion="28"', manifest)

        build_gradle = _read_text("app", "build.gradle.kts")
        for sig_flag in (
            "enableV1Signing = true",
            "enableV2Signing = true",
            "enableV3Signing = true",
        ):
            self.assertIn(sig_flag, build_gradle)

        net_cfg = _read_text("app", "src", "main", "res", "xml", "network_security_config.xml")
        self.assertIn('cleartextTrafficPermitted="false"', net_cfg)
        for forbidden_net in ('cleartextTrafficPermitted="true"', "127.0.0.1", "localhost"):
            self.assertNotIn(forbidden_net, net_cfg)

        main_kt = _read_text("app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt")
        for forbidden in (
            "installDownloadedApk",
            "ACTION_MANAGE_UNKNOWN_APP_SOURCES",
            "application/vnd.android.package-archive",
            "MIXED_CONTENT_ALWAYS_ALLOW",
            "allowFileAccess = true",
            "allowContentAccess = true",
            "ACTION_DELETE",
            "getPackageInfo",
            "isLegacyDebugBuildInstalled",
            "uninstallLegacyDebugBuild",
            "getSigningPackageInfoJson",
            "http://127.0.0.1",
            "http://localhost",
            "start_server",
        ):
            self.assertNotIn(forbidden, main_kt)
        for required in (
            "allowContentAccess = false",
            "setSupportMultipleWindows(false)",
            "safeBrowsingEnabled = true",
            "isAllowedExternalUri",
            "WebViewAssetLoader",
            "appassets.androidplatform.net",
            "setHttpAllowed(false)",
            "shouldInterceptRequest",
            "BoundedRangeInputStream",
            "Partial Content",
            "Range Not Satisfiable",
            "callApiAsync",
            "trustedAppOriginLoaded",
            "readClipboardText",
            "sync_android_storage_config",
            "hasPersistedTreePermission",
        ):
            self.assertIn(required, main_kt)

        storage_kt = _read_text("app", "src", "main", "java", "com", "beatvault", "android", "StorageHelper.kt")
        self.assertIn("isShareableAudioFile", storage_kt)
        self.assertIn("isDescendantOrSame", storage_kt)
        self.assertIn("queryOwnedMediaStoreAudioJson", storage_kt)

        host_kt = _read_text("app", "src", "main", "java", "com", "beatvault", "android", "AndroidHostBridge.kt")
        self.assertIn("queryOwnedMediaStoreAudioJson", host_kt)

        bridge_py = _read_text("app", "src", "main", "python", "mobile_server_bridge.py")
        for forbidden_py in ("ThreadingHTTPServer", "BaseHTTPRequestHandler", "http.server", "18765"):
            self.assertNotIn(forbidden_py, bridge_py)

        ffmpeg_py = _read_text("app", "src", "main", "python", "ffmpeg_bridge.py")
        for forbidden_ff in ("subprocess", "static_ffmpeg"):
            self.assertNotIn(forbidden_ff, ffmpeg_py)

        spotify_py = _read_text("app", "src", "main", "python", "spotify_service.py")
        self.assertNotIn('mount("http://"', spotify_py)

        ui_html = _read_text("app", "src", "main", "assets", "mobile_gui", "index.html")
        self.assertIn("callNativeApi", ui_html)
        self.assertIn("__bvResolveApi", ui_html)

        updater_src = _read_text("app", "src", "main", "python", "updater.py")
        self.assertNotIn("download_release_asset", updater_src)

    def test_http_403_recovery_avoids_forced_debug_clients_and_retries_fallbacks(self):
        captured_opts = []
        captured_queries = []

        def fake_jni_ffmpeg(in_path, out_path, codec, bitrate):
            with open(out_path, "wb") as f:
                f.write(make_minimal_mp3_bytes())
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_ffmpeg)

        class RetryYDL:
            def __init__(self, opts):
                self.opts = opts
                self.tmpl = opts.get("outtmpl", "")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, query, download=True):
                if not download:
                    return {
                        "entries": [
                            {"id": "vid_primary", "title": "Blinding Lights (Audio)", "duration": 200},
                            {"id": "vid_backup", "title": "Blinding Lights - The Weeknd", "duration": 201},
                        ]
                    }
                captured_opts.append(self.opts)
                captured_queries.append(query)
                # Leave a stale .part file on HTTP 403 attempt #1, succeed cleanly on HLS/alternate client fallback
                if len(captured_opts) == 1:
                    stale_part = self.tmpl.replace("%(ext)s", "webm.part")
                    with open(stale_part, "wb") as pf:
                        pf.write(b"PARTIAL_403")
                    raise Exception("ERROR: unable to download video data: HTTP Error 403: Forbidden")
                raw_path = self.tmpl.replace("%(ext)s", "mp4")
                with open(raw_path, "wb") as rf:
                    rf.write(b"HLS_AUDIO_STREAM")
                return {"title": "Blinding Lights", "duration": 200}

        trk = {"id": "sp1", "index": 1, "title": "Blinding Lights", "artist": "The Weeknd", "duration_ms": 200000}
        with patch("downloader.yt_dlp.YoutubeDL", RetryYDL), \
             patch("downloader.time.sleep"), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.embed_lyrics_to_mp3", return_value=True):
            worker = DownloadWorker(
                tracks=[trk],
                destination_folder=self.music_dir,
                playlist_title="Spotify Mix",
                export_public_music=False,
            )
            worker.run()

        self.assertEqual(worker.stats["completed"], 1)
        self.assertEqual(worker.stats["failed"], 0)
        self.assertGreaterEqual(len(captured_opts), 2)
        # Ensure broken hardcoded ["android_vr", "android", "web"] is absent from primary attempt
        self.assertNotIn("extractor_args", captured_opts[0])
        self.assertIn("m3u8", captured_opts[1].get("format", ""))
        self.assertTrue(os.path.isfile(trk["destination_file"]))

    def test_fast_duplicate_scan_playlist_cache_and_progressive_ui(self):
        from duplicate_detector import DuplicateDetector
        from platform_service import PlatformService

        ps = PlatformService()
        normalized = ps._normalize_youtube_inspect_url(
            "https://www.youtube.com/watch?v=fHI8X4OXluQ&list=PLMC9KNkIncKtPzgY-5rmhvj7fax8fdxoj"
        )
        self.assertEqual(normalized, "https://www.youtube.com/playlist?list=PLMC9KNkIncKtPzgY-5rmhvj7fax8fdxoj")
        mix_url = "https://www.youtube.com/watch?v=fHI8X4OXluQ&list=RDfHI8X4OXluQ"
        self.assertEqual(ps._normalize_youtube_inspect_url(mix_url), mix_url)

        existing = os.path.join(self.music_dir, "Night Drive - Synthwave.mp3")
        with open(existing, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        for i in range(40):
            with open(os.path.join(self.music_dir, f"Filler Song {i} - Artist {i}.mp3"), "wb") as ff:
                ff.write(b"\x00" * 32)

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        sample_tracks = [{"id": f"s{i}", "title": f"Unmatched Track {i}", "artist": f"Indie {i}"} for i in range(74)]
        sample_tracks.append({"id": "s_dup", "title": "Night Drives", "artist": "Synthwave"})

        scan_res = api.scan_duplicates(sample_tracks)
        self.assertTrue(scan_res["success"])
        self.assertEqual(scan_res["duplicate_count"], 1)
        self.assertIsNotNone(scan_res["tracks"][-1]["duplicate_info"])
        self.assertTrue(os.path.isfile(os.path.join(self.files_dir, "cache", "id3_meta_cache.json")))

        # Second scan hits warm cache cleanly
        scan_res2 = api.scan_duplicates(sample_tracks)
        self.assertEqual(scan_res2["duplicate_count"], 1)

        # Playlist TTL cache avoids repeated network metadata calls
        calls = []
        def fake_fetch(url):
            calls.append(url)
            return {"title": "Cached 75", "tracks": list(sample_tracks), "track_count": 75}

        with patch.object(api._platform_service, "fetch_metadata", side_effect=fake_fetch):
            r1 = api.load_playlist("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
            r2 = api.load_playlist("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
        self.assertTrue(r1["success"])
        self.assertTrue(r2["success"])
        self.assertTrue(r2.get("cached"))
        self.assertEqual(len(calls), 1)

        # Verify mobile UI shows Inspector immediately before background duplicate scan + lazy thumbnails
        html_path = os.path.join(MOBILE_GUI_DIR, "index.html")
        with open(html_path, encoding="utf-8") as fh:
            ui_html = fh.read()
        self.assertIn("App.inspectSeq", ui_html)
        self.assertIn("img.loading = 'lazy';", ui_html)
        self.assertLess(ui_html.index("switchView('inspector');"), ui_html.index("runDuplicateScan(seq)"))

    def test_full_apk_audit_fixes_share_flac_cancel_race_lyrics_and_ui_bridges(self):
        from duplicate_detector import DuplicateDetector
        from platform_service import PlatformService
        from lyrics_service import LyricsService

        # 1. Share wrapper extraction + snd.sc platform detection
        ps = PlatformService()
        self.assertEqual(
            ps._extract_clean_url("Here's a playlist for you! https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc."),
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc",
        )
        self.assertEqual(ps.detect_platform("https://snd.sc/xyz123"), "soundcloud")

        # 2. FLAC keep-both filename avoids overwriting existing .flac
        existing_flac = os.path.join(self.music_dir, "Night Drive - Synthwave.flac")
        with open(existing_flac, "wb") as f:
            f.write(make_minimal_flac_bytes())
        det = DuplicateDetector(self.music_dir)
        out_path, out_name = det.get_destination_filename("Night Drive", "Synthwave", allow_copy=True, ext=".flac")
        self.assertEqual(out_name, "Night Drive - Synthwave (1).flac")
        self.assertNotEqual(os.path.abspath(out_path), os.path.abspath(existing_flac))

        # 3. FLAC Vorbis lyrics embed even when save_lrc_file=False + Local Vault source tag
        target_flac = os.path.join(self.music_dir, "Embed Check - Artist.flac")

        class FakeYDL:
            def __init__(self, opts):
                self.tmpl = opts["outtmpl"]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, query, download=True):
                raw = self.tmpl.replace("%(ext)s", "webm")
                with open(raw, "wb") as rf:
                    rf.write(b"AUDIO")
                return {"title": query, "duration": 180}

        def fake_jni_audio(in_path, out_path, codec, bitrate):
            payload = make_minimal_flac_bytes() if str(codec).lower() == "flac" else make_minimal_mp3_bytes()
            with open(out_path, "wb") as f:
                f.write(payload)
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_audio)
        trk = {"id": "fl1", "index": 1, "title": "Embed Check", "artist": "Artist", "duration_ms": 180000}
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value={"synced": "[00:01.00]Line One", "plain": "Line One", "source": "LRCLIB"}):
            w = DownloadWorker(
                tracks=[trk],
                destination_folder=self.music_dir,
                audio_quality="flac",
                embed_lyrics=True,
                save_lrc_file=False,
                export_public_music=False,
            )
            w.run()

        self.assertEqual(w.stats["completed"], 1)
        self.assertFalse(os.path.exists(os.path.splitext(target_flac)[0] + ".lrc"))
        loaded_lyr = LyricsService.load_local_lyrics(target_flac)
        self.assertIsNotNone(loaded_lyr)
        self.assertIn("[00:01.00]Line One", loaded_lyr["synced"])
        self.assertEqual(loaded_lyr["source"], "Local Vault")

        # 3b. Headless duplicate check with no callback skips cleanly instead of hanging
        w_headless = DownloadWorker(
            tracks=[{"id": "t_headless", "title": "Night Drive", "artist": "Synthwave"}],
            destination_folder=self.music_dir,
        )
        w_headless.run()
        self.assertEqual(w_headless.stats["skipped"], 1)

        # 4. cancel_track on another track does NOT skip Track A awaiting duplicate decision
        prompts = []
        w_dup = DownloadWorker(tracks=[{"id": "tA", "title": "Night Drive", "artist": "Synthwave"}], destination_folder=self.music_dir)
        t_a = w_dup.tracks[0]
        def fake_prompt(tr, info):
            prompts.append(tr["id"])
            # Cancel unrelated track B while waiting, then resolve track A with skip
            def _driver():
                import time as _t
                _t.sleep(0.08)
                w_dup.cancel_track(track_id="unrelated_B")
                _t.sleep(0.15)
                w_dup.provide_duplicate_decision("download_again")
            threading.Thread(target=_driver, daemon=True).start()

        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value=None):
            w_dup.on_duplicate_detected = fake_prompt
            w_dup.run()
        self.assertEqual(prompts, ["tA"])
        self.assertEqual(w_dup.stats["completed"], 1)
        self.assertEqual(w_dup.stats["skipped"], 0)

        # 5. Kotlin + HTML audit checks
        android_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(android_root, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as fh:
            main_kt = fh.read()
        self.assertIn("readClipboardText", main_kt)
        self.assertIn("isPageLoaded", main_kt)
        self.assertIn("__beatvaultPendingOpenUpdate", main_kt)

        with open(os.path.join(android_root, "app", "src", "main", "java", "com", "beatvault", "android", "StorageHelper.kt"), encoding="utf-8") as fh:
            storage_kt = fh.read()
        self.assertIn("resolveContentAudioExt", storage_kt)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            ui_html = fh.read()
        for expected in (
            "lyricsFetchSeq",
            "isSeeking",
            "extractMusicUrl",
            "createDocumentFragment",
            "truncation_note",
            "npFavBtn",
            "npQueueSheet",
            "npVinylShowcase",
            "analyzeAudioSource",
            "fisherYatesShuffle",
            "lyricOffsetSec",
            "npSleepBtn",
            "npBack10Btn",
            "npFwd10Btn",
            "initNowPlayingSwipeDismiss",
            "--slider-progress",
            "np-hero-card",
            "extractCoverColors",
            "SPECTRUM_CAPS",
            "readClipboardText",
        ):
            self.assertIn(expected, ui_html)
        for removed in ("npVolumeSlider", "npMuteBtn", "syncMuteButtonUI", "legacyCleanupDialog", "legacyCleanupCard", "npSpeedBtn", "PLAYBACK_RATES", "vinyl-halo-ring"):
            self.assertNotIn(removed, ui_html)
        for v178_setting in (
            "setSaveLrcFile",
            "resetSettingsBtn",
            "privateVaultWarning",
            "mp3BitrateSection",
            "mp3BitrateModeHint",
            "storageModePublicCard",
            "storageModeSafCard",
            "storageModePrivateCard",
            "ANDROID v1.8.5",
        ):
            self.assertIn(v178_setting, ui_html)

    def test_large_playlist_over_100_spotify_pagination_apple_expansion_and_cache(self):
        from unittest.mock import MagicMock
        from spotify_service import SpotifyService
        from platform_service import PlatformService

        sp = SpotifyService()
        next_data = {
            "props": {
                "pageProps": {
                    "state": {
                        "settings": {"session": {"accessToken": "anon_tok"}},
                        "data": {
                            "entity": {
                                "title": "Android 230 List",
                                "authors": [{"name": "Tester"}],
                                "trackList": [
                                    {"uri": f"spotify:track:m{i}", "title": f"Track {i}", "subtitle": f"Art {i}", "duration": 180000}
                                    for i in range(1, 101)
                                ],
                            }
                        },
                    }
                }
            }
        }
        embed_html = f'<script id="__NEXT_DATA__">{json.dumps(next_data)}</script>'

        def fake_get(url, params=None, headers=None, **kwargs):
            resp = MagicMock()
            if "open.spotify.com/embed/" in url:
                resp.status_code = 200
                resp.text = embed_html
                return resp
            if "api.spotify.com/v1/playlists/" in url:
                off = int((params or {}).get("offset", 0))
                resp.status_code = 200
                if off == 100:
                    resp.json.return_value = {
                        "total": 230,
                        "next": "next",
                        "items": [
                            {"is_local": False, "track": {"id": f"m{i}", "uri": f"spotify:track:m{i}", "name": f"Track {i}", "duration_ms": 180000, "artists": [{"name": f"Art {i}"}], "album": {"name": "A100", "images": []}}}
                            for i in range(101, 201)
                        ],
                    }
                else:
                    resp.json.return_value = {
                        "total": 230,
                        "next": None,
                        "items": [
                            {"is_local": False, "track": {"id": f"m{i}", "uri": f"spotify:track:m{i}", "name": f"Track {i}", "duration_ms": 180000, "artists": [{"name": f"Art {i}"}], "album": {"name": "A200", "images": []}}}
                            for i in range(201, 231)
                        ],
                    }
                return resp
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(sp.session, "get", side_effect=fake_get), \
             patch.object(sp.session, "post", return_value=MagicMock(status_code=404)):
            res = sp.fetch_playlist_metadata("https://open.spotify.com/playlist/bigandroid230")
        self.assertEqual(res["total_tracks"], 230)
        self.assertEqual(len(res["tracks"]), 230)
        self.assertEqual(res["tracks"][229]["title"], "Track 230")
        self.assertEqual(res["tracks"][229]["index"], 230)

        # Pathfinder GraphQL primary pagination across 382 tracks without hitting /v1/
        sp_pf = SpotifyService()
        pf_offsets = []

        def fake_pf_post(url, headers=None, json=None, **kwargs):
            off = int(((json or {}).get("variables") or {}).get("offset", 0))
            pf_offsets.append(off)
            end = min(off + 100, 382)
            items = [
                {
                    "itemV2": {
                        "data": {
                            "__typename": "Track",
                            "name": f"Track {i}",
                            "uri": f"spotify:track:m{i}",
                            "trackDuration": {"totalMilliseconds": 180000},
                            "artists": {"items": [{"profile": {"name": f"Art {i}"}}]},
                            "albumOfTrack": {"name": f"Alb {i}", "coverArt": {"sources": []}},
                        }
                    }
                }
                for i in range(off + 1, end + 1)
            ]
            return MagicMock(status_code=200, json=lambda: {"data": {"playlistV2": {"content": {"totalCount": 382, "items": items}}}})

        with patch.object(sp_pf.session, "get", return_value=MagicMock(status_code=200, text=embed_html)) as mock_get, \
             patch.object(sp_pf.session, "post", side_effect=fake_pf_post):
            res_pf = sp_pf.fetch_playlist_metadata("https://open.spotify.com/playlist/0SUSZVMfI4APPr2nA10zBt")
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(pf_offsets, [100, 200, 300])
        self.assertEqual(res_pf["total_tracks"], 382)
        self.assertEqual(len(res_pf["tracks"]), 382)
        self.assertEqual(res_pf["tracks"][381]["title"], "Track 382")
        self.assertEqual(res_pf["tracks"][381]["album"], "Alb 382")

        # Truncated results must not be poisoned into _playlist_cache
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        call_count = 0

        def fake_fetch_truncated(url):
            nonlocal call_count
            call_count += 1
            return {
                "title": "Rate Limited List",
                "tracks": [{"title": "T1", "artist": "A1"}],
                "total_tracks": 1,
                "is_truncated": True,
                "truncation_note": "Rate limited",
            }

        with patch.object(api._platform_service, "fetch_metadata", side_effect=fake_fetch_truncated):
            r1 = api.load_playlist("https://open.spotify.com/playlist/temp429")
            r2 = api.load_playlist("https://open.spotify.com/playlist/temp429")
        self.assertTrue(r1["data"]["is_truncated"])
        self.assertFalse(r2.get("cached", False))
        self.assertEqual(call_count, 2)

        # Apple Music serialized trackLockup > 100 expansion
        ps = PlatformService()
        lockups = [
            {"title": f"AM {i}", "artistName": "Art", "duration": 150000, "artwork": {"template": "https://apple.com/{w}x{h}.{f}"}}
            for i in range(1, 126)
        ]
        am_html = (
            f'<script type="application/ld+json">{json.dumps({"@type": "MusicPlaylist", "name": "AM 125", "track": [{"name": "AM 1", "duration": "PT2M30S"}]})}</script>'
            f'<script id="serialized-server-data">{json.dumps({"itemKind": "trackLockup", "items": lockups})}</script>'
        )
        with patch.object(ps.session, "get", return_value=MagicMock(status_code=200, text=am_html)):
            am_res = ps._fetch_apple_music_metadata("https://music.apple.com/us/playlist/am125/pl.125")
        self.assertEqual(am_res["track_count"], 125)

    def test_same_version_build_update_detection_and_marker_parsing(self):
        from updater import UpdateChecker, parse_build_marker

        parsed = parse_build_marker(
            "Changelog line\n\n<!-- bv-build:version=1.7.7;run=42;commit=def5678;sha256=" + ("a" * 64) + " -->"
        )
        self.assertEqual(parsed["version"], "1.7.7")
        self.assertEqual(parsed["build_number"], 42)
        self.assertEqual(parsed["commit"], "def5678")
        self.assertEqual(parsed["sha256"], "a" * 64)

        fallback_parsed = parse_build_marker("Release footer: Build #19")
        self.assertEqual(fallback_parsed["build_number"], 19)

        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        release_list = [
            {
                "tag_name": "android-v1.7.7",
                "name": "BeatVault Android android-v1.7.7",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.7.7",
                "body": (
                    "<!-- bv-changelog-start -->\n"
                    "### Latest Build Changes (#42)\n"
                    "- New (Theme): Add Neon Pulse mobile accent theme\n"
                    "<!-- bv-changelog-end -->\n"
                    "**Full Changelog**: https://github.com/aadityashekhar321/BeatVault/compare/v1.7.4...android-v1.7.7\n"
                    "**Latest CI Build:** `v1.7.7` • Build `#42` (`def5678`)\n"
                    "<!-- bv-build:version=1.7.7;run=42;commit=def5678;sha256=" + ("b" * 64) + " -->"
                ),
                "assets": [
                    {
                        "name": "BeatVault-v1.7.7-android.apk",
                        "size": 60403852,
                        "digest": "sha256:" + ("b" * 64),
                        "browser_download_url": "https://github.com/aadityashekhar321/BeatVault/releases/download/android-v1.7.7/BeatVault-v1.7.7-android.apk",
                        "download_count": 50,
                    }
                ],
            }
        ]

        with patch("updater.requests.get", return_value=FakeResp(200, release_list)):
            # Older CI build (#41) on same 1.7.7 must detect same-version update (#42)
            older = UpdateChecker(current_version="1.7.7", current_build_number=41, current_build_commit="abc1234").check_for_updates(manual=True)
            self.assertTrue(older["success"])
            self.assertTrue(older["update_available"])
            self.assertTrue(older["same_version_update"])
            self.assertEqual(older["latest_version"], "1.7.7")
            self.assertEqual(older["latest_build_number"], 42)
            self.assertEqual(older["update_key"], "1.7.7-b42")
            self.assertIn("Build #42", older["status_message"])
            self.assertEqual(older["release_highlights"], ["New (Theme): Add Neon Pulse mobile accent theme"])
            self.assertEqual(older["release_summary"], "New (Theme): Add Neon Pulse mobile accent theme")

            # Same CI build (#42 / def5678) must report up-to-date
            current = UpdateChecker(current_version="1.7.7", current_build_number=42, current_build_commit="def5678").check_for_updates(manual=True)
            self.assertTrue(current["success"])
            self.assertFalse(current["update_available"])
            self.assertFalse(current["same_version_update"])
            self.assertIn("latest build", current["status_message"].lower())

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            ui_html = fh.read()
        for token in (
            "same_version_update",
            "update_key",
            "updLatestLabel",
            "app_build_number",
            "updNotesHeading",
            "updatePreviewNotes",
            "extractReleaseHighlightsClient",
            "renderUpdateHighlightsBox",
        ):
            self.assertIn(token, ui_html)

        android_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(android_root, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as fh:
            main_kt = fh.read()
        self.assertIn("What's New:", main_kt)
        self.assertIn("highlightLines", main_kt)

    def test_clear_cache_cleans_saf_and_temp_while_preserving_mediastore_map(self):
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        tmp_dir = os.path.join(self.temp_root, "android_tmp")
        saf_files_cache = os.path.join(self.files_dir, "cache", "saf_cache")
        os.makedirs(saf_files_cache, exist_ok=True)
        with open(os.path.join(saf_files_cache, "cached.mp3"), "wb") as f:
            f.write(b"\x00" * 2048)

        saf_meta = os.path.join(self.files_dir, "cache", "saf_meta_cache.json")
        id3_meta = os.path.join(self.files_dir, "cache", "id3_meta_cache.json")
        with open(saf_meta, "w", encoding="utf-8") as f:
            f.write('{"content://tree/doc1":{"title":"Track"}}')
        with open(id3_meta, "w", encoding="utf-8") as f:
            f.write('{"a.mp3":{"title":"A"}}')

        preserved_map = {
            "Keep - Song.mp3": {
                "uri": "content://media/external/audio/media/42",
                "subfolder": "BeatVault",
            }
        }
        with api._meta_lock:
            api._save_json_cache("mediastore_uri_map.json", preserved_map)
        ms_map_path = os.path.join(self.files_dir, "cache", "mediastore_uri_map.json")

        spot_dir = os.path.join(tmp_dir, "spot_dl_xyz")
        share_dir = os.path.join(tmp_dir, "share_tmp")
        tmp_saf_dir = os.path.join(tmp_dir, "saf_cache")
        for d in (spot_dir, share_dir, tmp_saf_dir):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(spot_dir, "raw.webm"), "wb") as f:
            f.write(b"\x01" * 1024)
        with open(os.path.join(share_dir, "shared.mp3"), "wb") as f:
            f.write(b"\x02" * 512)
        with open(os.path.join(tmp_saf_dir, "preview.mp3"), "wb") as f:
            f.write(b"\x03" * 256)

        with patch("android_api.tempfile.gettempdir", return_value=tmp_dir):
            lib_before = api.get_library_tracks()
            self.assertTrue(lib_before["success"])
            self.assertGreater(lib_before["stats"]["cache_bytes"], 3500)

            res = api.clear_cache()
            self.assertTrue(res["success"])
            self.assertGreater(res["freed_bytes"], 3500)

            self.assertFalse(os.path.exists(saf_files_cache))
            # Persistent metadata & MediaStore index survive temporary cache cleanup
            self.assertTrue(os.path.isfile(saf_meta))
            self.assertTrue(os.path.isfile(id3_meta))
            self.assertFalse(os.path.exists(spot_dir))
            self.assertFalse(os.path.exists(share_dir))
            self.assertFalse(os.path.exists(tmp_saf_dir))

            self.assertTrue(os.path.isfile(ms_map_path))
            with open(ms_map_path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), preserved_map)

            lib_after = api.get_library_tracks()
            self.assertEqual(lib_after["stats"]["cache_bytes"], 0)

    def test_mobile_ingest_responsive_grid_folder_chip_and_banner_ui(self):
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            ui_html = fh.read()
        for token in (
            "platform-grid",
            "ingestForm",
            "ingestPlatformHint",
            "ingestInlineError",
            "starter-chip",
            "liveBannerMeta",
            "liveBannerSub",
            "removeRecentIngest",
            "scroll-padding-bottom",
            'enterkeyhint="go"',
            "!e.isComposing",
        ):
            self.assertIn(token, ui_html, f"Mobile Ingest improvement token {token} missing")
        for dup_token in (
            "ingestFolderChip",
            "ingestQualityBtn",
            "ingestQualityDrawer",
            "insMp3Btn",
            "insFlacBtn",
            "insChooseFolderBtn",
            "libChooseFolderBtn",
        ):
            self.assertNotIn(dup_token, ui_html, f"Duplicate quality/folder control {dup_token} should live only in Settings")

    def test_private_vault_persistence_storage_mode_and_settings_concurrency(self):
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

        # Switch to Private App Vault via /api/set_storage_mode
        st, priv_res = router.dispatch_api(
            "POST",
            "/api/set_storage_mode",
            json.dumps({"mode": "private", "subfolder": "BeatVault"}),
        )
        self.assertEqual(st, 200)
        self.assertTrue(priv_res["success"])
        self.assertFalse(priv_res["settings"]["export_public_music"])
        self.assertEqual(priv_res["settings"]["destination_display"], "Private App Vault")
        self.assertEqual(priv_res["settings"]["custom_tree_uri"], "")

        # Simulate Android process restart: sync_android_storage_config with blank treeUri must preserve Private Vault!
        api2 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        synced = api2.sync_android_storage_config("", "Music/BeatVault", "Workout")
        self.assertTrue(synced["success"])
        self.assertFalse(synced["settings"]["export_public_music"])
        self.assertEqual(synced["settings"]["public_subfolder"], "Workout")
        self.assertEqual(synced["settings"]["destination_display"], "Private App Vault")

        # set_public_subfolder without explicit export_public preserves Private Vault when not switching from SAF
        sub_only = api2.set_public_subfolder("LateNight")
        self.assertFalse(sub_only["settings"]["export_public_music"])
        self.assertEqual(sub_only["settings"]["destination_display"], "Private App Vault")

        # Switching to SAF and back with explicit public mode restores Music/<subfolder>
        st2, saf_res = router.dispatch_api(
            "POST",
            "/api/set_storage_mode",
            json.dumps({"mode": "saf", "tree_uri": "content://tree/abc", "display_path": "SD Card/Music"}),
        )
        self.assertEqual(st2, 200)
        self.assertTrue(saf_res["settings"]["export_public_music"])
        self.assertEqual(saf_res["settings"]["custom_tree_uri"], "content://tree/abc")

        sync_saf = api2.sync_android_storage_config("content://tree/abc", "SD Card/Music", "LateNight")
        self.assertEqual(sync_saf["settings"]["custom_tree_uri"], "content://tree/abc")
        self.assertEqual(sync_saf["settings"]["destination_display"], "SD Card/Music")

        st3, pub_res = router.dispatch_api(
            "POST",
            "/api/set_storage_mode",
            json.dumps({"mode": "public", "subfolder": "Gym"}),
        )
        self.assertEqual(st3, 200)
        self.assertTrue(pub_res["settings"]["export_public_music"])
        self.assertEqual(pub_res["settings"]["destination_display"], "Music/Gym")

        # Thread-safe concurrent save_settings never corrupts settings.json
        errors = []

        def _writer(idx):
            try:
                for step in range(15):
                    res = api2.save_settings({"concurrency": (idx + step) % 4 + 1})
                    if not res.get("success"):
                        errors.append(res)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errors, [])
        self.assertTrue(api2.get_settings()["success"])

    def test_saf_library_isolation_cover_cache_survival_and_mediastore_sync(self):
        # Place an internal vault track that must NOT leak into SAF Library view/stats
        internal_mp3 = os.path.join(self.music_dir, "Internal Only - Hidden.mp3")
        with open(internal_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())

        chosen_dir = os.path.join(self.temp_root, "SafIsolated")
        os.makedirs(chosen_dir, exist_ok=True)
        saf_mp3 = os.path.join(chosen_dir, "Saf Song - Saf Artist.mp3")
        with open(saf_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        from mutagen.id3 import ID3, TIT2, TPE1, APIC
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Saf Song"))
        tags.add(TPE1(encoding=3, text="Saf Artist"))
        tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=MINIMAL_PNG))
        tags.save(saf_mp3, v2_version=3)

        tree_uri = "content://com.android.externalstorage.documents/tree/primary%3ASafIsolated"
        doc_uri = f"{tree_uri}/document/Saf%20Song%20-%20Saf%20Artist.mp3"
        list_calls = []
        copy_calls = []

        def fake_list_saf(t_uri):
            list_calls.append(t_uri)
            st = os.stat(saf_mp3)
            return [{
                "uri": doc_uri,
                "name": "Saf Song - Saf Artist.mp3",
                "mime_type": "audio/mpeg",
                "size_bytes": st.st_size,
                "last_modified_ms": int(st.st_mtime * 1000),
                "has_lrc": False,
                "lrc_uri": "",
            }]

        def fake_copy_saf(uri, dest_path):
            copy_calls.append(uri)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            shutil.copy2(saf_mp3, dest_path)
            return True

        ffmpeg_bridge.set_android_saf_handlers(list_fn=fake_list_saf, copy_fn=fake_copy_saf)

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        api.apply_android_folder_selection(tree_uri, "Internal Storage/SafIsolated")
        lib = api.get_library_tracks()
        self.assertTrue(lib["success"])
        self.assertEqual(len(lib["tracks"]), 1)
        self.assertEqual(lib["tracks"][0]["title"], "Saf Song")
        self.assertEqual(lib["stats"]["total_tracks"], 1)
        self.assertEqual(lib["stats"]["total_bytes"], os.path.getsize(saf_mp3))

        # First cover load materializes & populates cover_cache
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
        st1, mime1, payload1 = router.get_cover_payload(doc_uri)
        self.assertEqual(st1, 200)
        self.assertEqual(mime1, "image/png")
        self.assertEqual(payload1, MINIMAL_PNG)
        self.assertEqual(len(copy_calls), 1)

        # Clear temporary engine cache (deletes saf_cache audio, keeps cover_cache + saf_meta_cache.json)
        clr = api.clear_cache()
        self.assertTrue(clr["success"])
        self.assertTrue(os.path.isfile(os.path.join(self.files_dir, "cache", "saf_meta_cache.json")))

        # Second cover load hits cover_cache directly without calling list_saf_files or copySafUriToFile!
        list_count_before = len(list_calls)
        copy_count_before = len(copy_calls)
        st2, mime2, payload2 = router.get_cover_payload(doc_uri)
        self.assertEqual(st2, 200)
        self.assertEqual(mime2, "image/png")
        self.assertEqual(payload2, MINIMAL_PNG)
        self.assertEqual(len(list_calls), list_count_before)
        self.assertEqual(len(copy_calls), copy_count_before)

        # Switching to Public Music includes MediaStore-owned audio; Private Vault omits MediaStore query
        ms_queries = []
        ffmpeg_bridge._mediastore_querier = lambda sub: (
            ms_queries.append(sub)
            or [{
                "uri": "content://media/external/audio/media/77",
                "name": "External Public - Artist.mp3",
                "mime_type": "audio/mpeg",
                "size_bytes": 4096,
                "last_modified_ms": 1700000000000,
                "duration_ms": 125000,
                "title": "External Public",
                "artist": "Artist",
                "album": "Public Album",
            }]
        )
        try:
            api.set_storage_mode("public", subfolder="BeatVault")
            pub_lib = api.get_library_tracks()
            self.assertEqual(ms_queries, ["BeatVault"])
            titles = {t["title"] for t in pub_lib["tracks"]}
            self.assertIn("External Public", titles)
            self.assertIn("Internal Only", titles)

            ms_queries.clear()
            api.set_storage_mode("private", subfolder="BeatVault")
            priv_lib = api.get_library_tracks()
            self.assertEqual(ms_queries, [])
            self.assertEqual([t["title"] for t in priv_lib["tracks"]], ["Internal Only"])
        finally:
            ffmpeg_bridge._mediastore_querier = None

    def test_lyrics_service_duration_strings_short_timestamps_sylt_and_force_online(self):
        from lyrics_service import LyricsService
        from mutagen.id3 import ID3, SYLT

        # 1. 1-3 digit LRC timestamps
        self.assertEqual(LyricsService.parse_timecode("[1:23.45]"), 83.45)
        self.assertEqual(LyricsService.parse_timecode("[2:05.5]"), 125.5)
        parsed = LyricsService.parse_lrc("[1:23.45]First\n[2:05.5]Second")
        self.assertEqual(parsed, [{"time": 83.45, "text": "First"}, {"time": 125.5, "text": "Second"}])

        # 2. SYLT frame extraction
        sylt_mp3 = os.path.join(self.music_dir, "Sylt Song - Sylt Artist.mp3")
        with open(sylt_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        tags = ID3()
        tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="Sync", text=[("Hello SYLT", 1500), ("World SYLT", 65250)]))
        tags.save(sylt_mp3, v2_version=3)
        local = LyricsService.load_local_lyrics(sylt_mp3)
        self.assertIsNotNone(local)
        self.assertIn("[00:01.50]Hello SYLT", local["synced"])
        self.assertIn("[01:05.25]World SYLT", local["synced"])
        self.assertIn("World SYLT", local["plain"])

        # 3. String duration_sec ("3:30" -> 210) & force_online bypassing local .lrc
        lrc_mp3 = os.path.join(self.music_dir, "Local Track - Artist.mp3")
        with open(lrc_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        with open(os.path.splitext(lrc_mp3)[0] + ".lrc", "w", encoding="utf-8") as lf:
            lf.write("[00:01.00]Stale local line")

        class FakeResp:
            status_code = 200
            @staticmethod
            def json():
                return {"plainLyrics": "Fresh online", "syncedLyrics": "[00:02.00]Fresh online"}

        captured_params = []

        def fake_get(url, params=None, **kwargs):
            captured_params.append((url, dict(params or {})))
            return FakeResp()

        with patch("lyrics_service.requests.get", side_effect=fake_get):
            offline_res = LyricsService.fetch_lyrics("Local Track", "Artist", duration_sec="3:30", file_path=lrc_mp3)
            self.assertEqual(offline_res["synced"], "[00:01.00]Stale local line")
            self.assertEqual(captured_params, [])

            online_res = LyricsService.fetch_lyrics(
                "Local Track", "Artist", duration_sec="3:30", file_path=lrc_mp3, force_online=True
            )
            self.assertEqual(online_res["synced"], "[00:02.00]Fresh online")
            self.assertEqual(captured_params[0][1]["duration"], 210)

            api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            st, api_res = router.dispatch_api(
                "POST",
                "/api/get_lyrics",
                json.dumps({
                    "title": "Local Track",
                    "artist": "Artist",
                    "duration_sec": "3:30",
                    "file_path": lrc_mp3,
                    "force_online": True,
                }),
            )
            self.assertEqual(st, 200)
            self.assertTrue(api_res["success"])
            self.assertEqual(api_res["lyrics"]["synced"], "[00:02.00]Fresh online")

    def test_duplicate_detector_word_boundary_and_empty_id3_artist(self):
        from duplicate_detector import DuplicateDetector
        from mutagen.id3 import ID3, TIT2

        # Word boundary checks
        self.assertTrue(DuplicateDetector._contains_phrase("hello", "hello world"))
        self.assertFalse(DuplicateDetector._contains_phrase("hello", "helloween"))

        for fname in ("Hello World - Adele.mp3", "Helloween - Adele.mp3"):
            with open(os.path.join(self.music_dir, fname), "wb") as f:
                f.write(make_minimal_mp3_bytes())

        # Empty ID3 artist must NOT match a different artist at 1.0
        unknown_artist_mp3 = os.path.join(self.music_dir, "mystery_file.mp3")
        with open(unknown_artist_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Dream"))
        tags.save(unknown_artist_mp3, v2_version=3)

        det = DuplicateDetector(self.music_dir)
        self.assertIsNone(det.check_duplicate("Hello", "Adele"))
        self.assertIsNone(det.check_duplicate("Dream", "Coldplay"))
        self.assertIsNotNone(det.check_duplicate("Dream", ""))

        # Exact title + artist match still hits cleanly
        exact_mp3 = os.path.join(self.music_dir, "Hello - Adele.mp3")
        with open(exact_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())
        det.refresh_cache()
        hit = det.check_duplicate("Hello", "Adele")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["match_type"], "filename_exact")

    def test_download_worker_autoskip_progress_format_replace_export_fail_and_wifi(self):
        # 1. Non-100% progress for failed/cancelled tracks
        w_prog = DownloadWorker(tracks=[{"id": "p1", "title": "FailTrack", "artist": "Art"}], destination_folder=self.music_dir)
        emitted = []
        w_prog.on_track_complete = lambda payload: emitted.append(payload)
        t_fail = {"id": "f1", "title": "F", "artist": "A", "status": "failed", "progress": 42.0}
        w_prog._emit_track_complete(t_fail)
        self.assertEqual(emitted[-1]["percent"], 42.0)
        self.assertEqual(t_fail["progress"], 42.0)

        # 2. auto_skip_duplicates=True forwarded via AndroidAppAPI.start_download skips without UI modal
        existing_mp3 = os.path.join(self.music_dir, "Skyline - Pulse.mp3")
        with open(existing_mp3, "wb") as f:
            f.write(make_minimal_mp3_bytes())

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        api.save_settings({"auto_skip_duplicates": True, "export_public_music": False})
        res_skip = api.start_download([{"id": "sk1", "title": "Skyline", "artist": "Pulse"}])
        self.assertTrue(res_skip["success"])
        self.assertIn("latest_event_seq", res_skip)
        api._worker_thread.join(timeout=10)
        self.assertEqual(api.current_worker.stats["skipped"], 1)
        events_after = api.poll_events(0)
        self.assertFalse(any(e["event"] == "duplicate_detected" for e in events_after["events"]))
        status_res = api.get_status()
        self.assertIn("latest_event_seq", status_res)
        self.assertIn("queue", status_res)

        # 3. Format-switch duplicate replace (.mp3 -> .flac), real album tag, FLAC plain-only .lrc guard
        ms_deleted = []
        ms_exported = []
        ffmpeg_bridge.set_android_mediastore_deleter(lambda fn, sub, uri: (ms_deleted.append(fn) or True))
        ffmpeg_bridge.set_android_mediastore_exporter(
            lambda path, title="", artist="", album="", tree_uri="", subfolder="": (
                ms_exported.append((os.path.basename(path), album)) or f"content://media/external/audio/media/{len(ms_exported)}"
            )
        )
        def fake_jni_write(in_p, out_p, codec, bitrate):
            with open(out_p, "wb") as f:
                f.write(make_minimal_flac_bytes() if codec == "flac" else make_minimal_mp3_bytes())
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(fake_jni_write)

        class FakeYDL:
            def __init__(self, opts):
                self.tmpl = opts["outtmpl"]
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, query, download=True):
                with open(self.tmpl.replace("%(ext)s", "webm"), "wb") as rf:
                    rf.write(b"RAW")
                return {"title": query, "duration": 180}

        trk_rep = {"id": "rep1", "index": 1, "title": "Skyline", "artist": "Pulse", "album": "Midnight LP", "duration_ms": 180000}
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value={"plain": "Plain only", "synced": "", "source": "Test"}):
            w_rep = DownloadWorker(
                tracks=[trk_rep],
                destination_folder=self.music_dir,
                playlist_title="Playlist Fallback",
                audio_quality="flac",
                embed_lyrics=True,
                save_lrc_file=True,
                export_public_music=True,
            )
            w_rep.on_duplicate_detected = lambda tr, info: w_rep.provide_duplicate_decision("replace")
            w_rep.run()

        self.assertEqual(w_rep.stats["completed"], 1)
        self.assertFalse(os.path.exists(existing_mp3))
        new_flac = os.path.join(self.music_dir, "Skyline - Pulse.flac")
        self.assertTrue(os.path.isfile(new_flac))
        self.assertFalse(os.path.exists(os.path.splitext(new_flac)[0] + ".lrc"))
        self.assertEqual(ms_deleted, ["Skyline - Pulse.mp3"])
        self.assertEqual(ms_exported, [("Skyline - Pulse.flac", "Midnight LP")])

        # 4. SAF format-switch replace deletes old_uri + lrc_uri + updates extra_saf_entries;
        #    and export_to_mediastore returning None fails explicitly instead of marking completed
        saf_deleted = []
        ffmpeg_bridge.set_android_saf_handlers(
            delete_fn=lambda au, lu="": (saf_deleted.append((au, lu)) or True)
        )
        ffmpeg_bridge.set_android_mediastore_exporter(
            lambda path, title="", artist="", album="", tree_uri="", subfolder="": "content://tree/1/doc/new.flac"
        )
        w_saf_rep = DownloadWorker(
            tracks=[{"id": "sr1", "title": "SafHit", "artist": "Art"}],
            destination_folder=self.music_dir,
            audio_quality="flac",
            custom_tree_uri="content://tree/1",
            extra_saf_entries=[{
                "uri": "content://tree/1/doc/old.mp3",
                "name": "SafHit - Art.mp3",
                "size_bytes": 1234,
                "has_lrc": True,
                "lrc_uri": "content://tree/1/doc/old.lrc",
            }],
        )
        w_saf_rep.on_duplicate_detected = lambda tr, info: w_saf_rep.provide_duplicate_decision("replace")
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value=None):
            w_saf_rep.run()
        self.assertEqual(w_saf_rep.stats["completed"], 1)
        self.assertEqual(saf_deleted, [("content://tree/1/doc/old.mp3", "content://tree/1/doc/old.lrc")])
        self.assertEqual([e["uri"] for e in w_saf_rep.extra_saf_entries], ["content://tree/1/doc/new.flac"])

        # Export returning None with active custom_tree_uri fails cleanly
        ffmpeg_bridge.set_android_mediastore_exporter(lambda *a, **kw: None)
        fail_saf_trk = {"id": "sf1", "title": "BrokenSaf", "artist": "Art"}
        w_saf_fail = DownloadWorker(
            tracks=[fail_saf_trk],
            destination_folder=self.music_dir,
            custom_tree_uri="content://tree/1",
        )
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value=None):
            w_saf_fail.run()
        self.assertEqual(w_saf_fail.stats["failed"], 1)
        self.assertEqual(fail_saf_trk["status"], "failed")
        self.assertEqual(fail_saf_trk["error_message"], "Failed to export file to selected phone folder")

        # 5. wifi_only mid-batch check stops gracefully when Wi-Fi disconnects
        wifi_trk = {"id": "wf1", "title": "CellularStop", "artist": "Art"}
        w_wifi = DownloadWorker(
            tracks=[wifi_trk],
            destination_folder=self.music_dir,
            wifi_only=True,
            connectivity_check_fn=lambda: {"connected": True, "is_wifi": False, "is_metered": True},
        )
        w_wifi.run()
        self.assertEqual(w_wifi.stats["failed"], 1)
        self.assertIn("Wi-Fi Only", wifi_trk["error_message"])

        # 6. start_download clears stale prior-session events while advancing sequence numbers
        prev_seq = api.get_status()["latest_event_seq"]
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.fetch_lyrics", return_value=None):
            ffmpeg_bridge.set_android_mediastore_exporter(lambda *a, **kw: None)
            api.save_settings({"export_public_music": False, "custom_tree_uri": ""})
            start2 = api.start_download([{"id": "new1", "title": "Fresh Session", "artist": "Art"}])
            self.assertEqual(start2["latest_event_seq"], prev_seq)
            api._worker_thread.join(timeout=10)
        polled = api.poll_events(since=prev_seq)
        self.assertTrue(all(e["seq"] > prev_seq for e in polled["events"]))
        self.assertFalse(any(e["event"] == "duplicate_detected" for e in polled["events"]))

        # 7. pause/resume preserves 'converting' status; cancel_track matches precisely & deletes late-cancelled output
        conv_track = {"id": "p_conv", "title": "PauseConv", "artist": "Art"}
        w_pause = DownloadWorker(tracks=[conv_track], destination_folder=self.music_dir)
        conv_track["status"] = "converting"
        conv_track["status_message"] = "Converting audio to 192kbps MP3..."
        w_pause.stats["active_tracks"] = [conv_track]
        w_pause.pause()
        self.assertEqual(conv_track["status"], "paused")
        self.assertEqual(conv_track["status_message"], "Paused during conversion")
        w_pause.resume()
        self.assertEqual(conv_track["status"], "converting")
        self.assertEqual(conv_track["status_message"], "Converting audio to 192kbps MP3...")

        # cancel_track(title='Same', artist='Artist One') must NOT cancel 'Same' by 'Artist Two'
        ffmpeg_cancel_calls = []
        ffmpeg_bridge.set_android_ffmpeg_canceller(lambda: ffmpeg_cancel_calls.append(True))
        t_one = {"id": "c_one", "title": "Same", "artist": "Artist One"}
        t_two = {"id": "c_two", "title": "Same", "artist": "Artist Two"}
        w_ct = DownloadWorker(tracks=[t_one, t_two], destination_folder=self.music_dir, export_public_music=False)
        w_ct.cancel_track(title="Same", artist="Artist One")
        self.assertTrue(w_ct._is_cancelled(t_one))
        self.assertFalse(w_ct._is_cancelled(t_two))
        # No active FFmpeg on c_one yet -> cancel_active_ffmpeg NOT invoked prematurely
        self.assertEqual(ffmpeg_cancel_calls, [])

        # Cancelling while track finishes FFmpeg cleans up saved file and marks cancelled
        t_late = {"id": "late1", "title": "LateCancel", "artist": "Art"}
        def late_cancel_ffmpeg(in_p, out_p, codec, bitrate):
            with open(out_p, "wb") as f:
                f.write(make_minimal_mp3_bytes())
            w_late.cancel_track(track_id="late1")
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(late_cancel_ffmpeg)
        w_late = DownloadWorker(tracks=[t_late], destination_folder=self.music_dir, export_public_music=False)
        with patch("downloader.yt_dlp.YoutubeDL", FakeYDL), \
             patch.object(DownloadWorker, "_resolve_cover_bytes", return_value=None), \
             patch("downloader.LyricsService.embed_lyrics_to_mp3", return_value=True):
            w_late.run()
        self.assertEqual(w_late.stats["cancelled"], 1)
        self.assertEqual(w_late.stats["completed"], 0)
        self.assertEqual(t_late["status"], "cancelled")
        self.assertFalse(os.path.exists(os.path.join(self.music_dir, "LateCancel - Art.mp3")))

    def test_v179_storage_mode_alias_dots_sanitizer_and_bv_heq_loader(self):
        """Verify /api/set_storage_mode accepts storage_mode alias, rejects dot-only subfolders, and mobile_gui wires BV-HEQ."""
        tmp_dir = tempfile.mkdtemp(prefix="bv_v179_qa_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            status, res = router.dispatch_api(
                "POST",
                "/api/set_storage_mode",
                json.dumps({"storage_mode": "private"}),
            )
            self.assertEqual(status, 200)
            self.assertTrue(res.get("success"), res)
            self.assertFalse(res["settings"]["export_public_music"])
            self.assertEqual(res["settings"]["destination_display"], "Private App Vault")

            self.assertEqual(api._sanitize_subfolder("."), "BeatVault")
            self.assertEqual(api._sanitize_subfolder(".."), "BeatVault")
            self.assertEqual(api._sanitize_subfolder(".../../MyTunes"), "MyTunes")

            with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
                ui_html = fh.read()
            for token in (
                "BeatVaultLoader",
                "createTrackSkeletons",
                "setProgressFill",
                "bv-eq--dual",
                "bv-skel-row",
                "bv-motion-paused",
                "text-align: left;",
                ".btn-secondary",
                ".btn-compact",
                "BeatVaultAndroid.setStorageMode",
                "_libLoadPromise",
                "1.8.5",
            ):
                self.assertIn(token, ui_html, f"Expected Android v1.8.4 UI token missing: {token}")

            kotlin_dir = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android")
            with open(os.path.join(kotlin_dir, "MainActivity.kt"), encoding="utf-8") as kf:
                kt_main = kf.read()
            self.assertIn("fun setStorageMode", kt_main)
            with open(os.path.join(kotlin_dir, "StorageHelper.kt"), encoding="utf-8") as sf:
                kt_storage = sf.read()
            self.assertIn("KEY_STORAGE_MODE", kt_storage)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_v1710_settings_ui_and_storage_stats_api(self):
        """Verify Android v1.7.10+ Settings UI fixes (collapsed inactive SAF, .is-dimmed, confirmResetDialog, /api/get_storage_stats)."""
        from version import __version__
        import mobile_server_bridge
        self.assertEqual(__version__, "1.8.5")

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v1710_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            sample_mp3 = os.path.join(music_dir, "Track - Artist.mp3")
            with open(sample_mp3, "wb") as f:
                f.write(b"0" * 2048)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            status, res = router.dispatch_api("GET", "/api/get_storage_stats", "")
            self.assertEqual(status, 200)
            self.assertTrue(res["success"])
            self.assertGreaterEqual(res["stats"]["total_tracks"], 1)
            self.assertGreaterEqual(res["stats"]["mp3_bytes"], 2048)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            ui_html = fh.read()
        for token in (
            ".storage-mode-card:not(.is-active) .storage-mode-body",
            ".folder-preset-grid",
            'id="confirmResetDialog"',
            "mp3BitrateSection').classList.toggle('is-dimmed'",
            "loadStorageStats",
            "Sonic Green",
            "Neon Purple",
        ):
            self.assertIn(token, ui_html, f"Expected Android v1.7.10 Settings token missing: {token}")

    def test_v179_same_version_online_full_stream_resolution(self):
        """Verify Android routes online audio cleanly through in-process HTTPS proxy."""
        from version import __version__
        import mobile_server_bridge
        self.assertEqual(__version__, "1.8.5")

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_stream_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            with patch.object(
                api._stream_resolver,
                "resolve",
                return_value={
                    "success": True,
                    "stream_url": "https://cdn.example.com/android_full.m4a",
                    "stream_key": "k_android_1",
                    "ext": "m4a",
                    "duration": 225,
                    "duration_formatted": "3:45",
                    "cached": False,
                },
            ) as mocked_resolve:
                status, res = router.dispatch_api(
                    "POST",
                    "/api/get_online_stream_url",
                    json.dumps({"title": "Levitating", "artist": "Dua Lipa", "track_id": "t99", "force_refresh": True}),
                )
                self.assertEqual(status, 200)
                self.assertTrue(res["success"])
                self.assertEqual(res["stream_url"], "/api/online_stream?key=k_android_1")
                self.assertEqual(res["cdn_url"], "https://cdn.example.com/android_full.m4a")
                self.assertEqual(res["duration"], 225)
                self.assertTrue(mocked_resolve.call_args.kwargs.get("force_refresh"))

            # Verify Chaquopy target lookup & force_refresh bridge helper
            mobile_server_bridge._router_instance = router
            try:
                api._stream_resolver._targets["k_android_1"] = {
                    "url": "https://cdn.example.com/android_full.m4a",
                    "headers": {"User-Agent": "TestYDL/1.0"},
                    "mime": "audio/mp4",
                    "title": "Levitating",
                    "artist": "Dua Lipa",
                    "track_id": "t99",
                    "direct_url": "",
                    "cache_key": "ck1",
                    "ts": 9e12,
                }
                tgt = json.loads(mobile_server_bridge.get_online_stream_target_json("k_android_1", False))
                self.assertTrue(tgt["found"])
                self.assertEqual(tgt["url"], "https://cdn.example.com/android_full.m4a")
                self.assertEqual(tgt["headers"]["User-Agent"], "TestYDL/1.0")
            finally:
                mobile_server_bridge._router_instance = None

            with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
                ui_html = fh.read()
            for token in (
                "/api/get_online_stream_url",
                "/api/online_stream",
                "prefetchOnlineStream",
                "isLocalDecodableStream",
                "syncInspectorRowPlayStates",
                "getTrackStableKey",
                "_streamRetryAttempted",
                "_fullStreamResolved",
                "Playing 30s preview (full stream unavailable)",
                "App.player.loadSeq",
                "audio-resolve",
            ):
                self.assertIn(token, ui_html, f"Expected Android full-stream UI token missing: {token}")

            kotlin_main = os.path.join(
                ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"
            )
            with open(kotlin_main, encoding="utf-8") as kf:
                kt_text = kf.read()
            for kt_token in (
                "/api/online_stream",
                "serveOnlineStreamResponse",
                "openHttpsUpstreamConnection",
                "get_online_stream_target_json",
                """startsWith("https://", ignoreCase = true)""",
            ):
                self.assertIn(kt_token, kt_text, f"Expected MainActivity.kt streaming token missing: {kt_token}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_smart_vault_mediastore_scan_and_mini_player_dismiss_ui(self):
        from duplicate_detector import DuplicateDetector
        import ffmpeg_bridge

        self.assertEqual(
            DuplicateDetector._split_artists("DJ Anemia x Sixnite, Alex"),
            ["dj anemia", "sixnite", "alex"],
        )

        prev_querier = getattr(ffmpeg_bridge, "_mediastore_querier", None)
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        try:
            # Simulate a song exported only to Public Music MediaStore (absent from private dir)
            ffmpeg_bridge._mediastore_querier = lambda sub: [
                {
                    "uri": "content://media/external/audio/media/901",
                    "name": "Kesariya - Arijit Singh.mp3",
                    "title": "Kesariya",
                    "artist": "Arijit Singh",
                    "size_bytes": 4194304,
                    "last_modified_ms": 1700000000000,
                },
                {
                    "uri": "content://media/external/audio/media/902",
                    "name": "Apna Bana Le (Slowed + Reverb) - Arijit Singh.mp3",
                    "title": "Apna Bana Le (Slowed + Reverb)",
                    "artist": "Arijit Singh",
                    "size_bytes": 4000000,
                    "last_modified_ms": 1700000000000,
                },
            ]
            scan_res = api.scan_duplicates([
                {"id": "1", "title": 'Kesariya - From "Brahmastra"', "artist": "Pritam, Arijit Singh"},
                {"id": "2", "title": "Apna Bana Le", "artist": "Arijit Singh"},
                {"id": "3", "title": "Apna Bana Le - Slowed & Reverb", "artist": "Arijit Singh"},
            ])
            self.assertTrue(scan_res["success"])
            self.assertEqual(scan_res["duplicate_count"], 2)
            self.assertIsNotNone(scan_res["tracks"][0]["duplicate_info"])
            self.assertIsNone(scan_res["tracks"][1]["duplicate_info"])
            self.assertIsNotNone(scan_res["tracks"][2]["duplicate_info"])
        finally:
            ffmpeg_bridge._mediastore_querier = prev_querier

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            mob_html = fh.read()
        self.assertIn('id="miniPlayer" class="mini-player hidden"', mob_html)
        self.assertIn('id="miniDismissBtn"', mob_html)
        self.assertIn("stopAndDismissPlayback", mob_html)

    def test_v1711_local_playback_reliability_hardening(self):
        """Verify atomic saf_cache copy, truncated file recovery, cross-folder URI resolution, and Kotlin/JS hardening."""
        from concurrent.futures import ThreadPoolExecutor
        import time
        import mobile_server_bridge

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v1711_")
        prev_saf_lister = ffmpeg_bridge._saf_lister
        prev_materializer = ffmpeg_bridge._saf_materializer
        prev_resolver = ffmpeg_bridge._content_uri_resolver
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            api.save_settings({
                "storageMode": "saf",
                "customTreeUri": "content://com.android.externalstorage.documents/tree/primary%3AMusic",
                "customTreeLabel": "Music",
            })

            doc_uri = "content://com.android.externalstorage.documents/tree/primary%3AMusic/document/primary%3AMusic%2FAnthem.mp3"
            payload = b"ID3v2-TEST-AUDIO" * 1024  # 16384 bytes
            copy_calls = []

            ffmpeg_bridge._saf_lister = lambda _tree: [{
                "uri": doc_uri,
                "name": "Anthem.mp3",
                "size_bytes": len(payload),
                "last_modified_ms": 1700000000000,
                "lrc_uri": "",
            }]

            def full_copy(uri, dest_path):
                self.assertEqual(uri, doc_uri)
                self.assertIn(".saf_", os.path.basename(dest_path))
                time.sleep(0.03)
                with open(dest_path, "wb") as out_f:
                    out_f.write(payload)
                copy_calls.append(dest_path)
                return True

            ffmpeg_bridge._saf_materializer = full_copy

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: api.materialize_saf_uri(doc_uri), range(6)))

            self.assertEqual(len(set(results)), 1)
            cache_path = results[0]
            self.assertIsNotNone(cache_path)
            self.assertEqual(os.path.getsize(cache_path), len(payload))
            self.assertEqual(len(copy_calls), 1)

            # Truncated partial file in saf_cache must be detected and re-materialized cleanly.
            with open(cache_path, "wb") as corrupt_f:
                corrupt_f.write(b"PARTIAL")
            with api._saf_materialize_guard:
                api._materialized_uri_cache.pop(doc_uri, None)

            recovered = api.materialize_saf_uri(doc_uri)
            self.assertEqual(recovered, cache_path)
            self.assertEqual(os.path.getsize(cache_path), len(payload))
            self.assertEqual(len(copy_calls), 2)

            # Failed/incomplete SAF copy must return None and leave no partial cache or temp file behind.
            os.remove(cache_path)
            with api._saf_materialize_guard:
                api._materialized_uri_cache.pop(doc_uri, None)

            def short_copy(_uri, dest_path):
                with open(dest_path, "wb") as out_f:
                    out_f.write(b"SHORT")
                return True

            ffmpeg_bridge._saf_materializer = short_copy
            self.assertIsNone(api.materialize_saf_uri(doc_uri))
            self.assertFalse(os.path.exists(cache_path))
            leftover_tmps = [
                n for n in os.listdir(os.path.dirname(cache_path)) if n.startswith(".saf_")
            ]
            self.assertEqual(leftover_tmps, [])

            # Cross-subfolder / cross-mode fallback via resolve_content_uri_meta
            legacy_uri = "content://media/external/audio/media/9999"
            legacy_payload = b"LEGACY-MEDIASTORE-AUDIO" * 512
            api.save_settings({"storageMode": "private", "customTreeUri": ""})
            ffmpeg_bridge._content_uri_resolver = lambda u: (
                {"found": True, "uri": u, "name": "LegacySong.mp3", "size_bytes": len(legacy_payload)}
                if u == legacy_uri
                else None
            )

            def legacy_copy(_u, dest_path):
                with open(dest_path, "wb") as out_f:
                    out_f.write(legacy_payload)
                return True

            ffmpeg_bridge._saf_materializer = legacy_copy
            legacy_cached = api.materialize_saf_uri(legacy_uri)
            self.assertIsNotNone(legacy_cached)
            self.assertEqual(os.path.getsize(legacy_cached), len(legacy_payload))

            # Path safety check for app_files/Music and public external Music subfolders
            app_music_mp3 = os.path.join(app_dir, "Music", "Downloaded.mp3")
            self.assertTrue(mobile_server_bridge._is_path_allowed(api, app_music_mp3))
            outside_path = os.path.join(os.path.abspath(os.sep), "bv_outside_untrusted", "outside.mp3")
            self.assertFalse(mobile_server_bridge._is_path_allowed(api, outside_path))

            from unittest.mock import patch

            with patch.object(api, "get_default_folder", return_value="/storage/emulated/0/Music/BeatVault"):
                self.assertTrue(
                    mobile_server_bridge._is_path_allowed(api, "/storage/emulated/0/Music/Hindi/Old.mp3")
                )
                self.assertFalse(
                    mobile_server_bridge._is_path_allowed(api, "/storage/emulated/0/Music/Hindi/secret.txt")
                )
        finally:
            ffmpeg_bridge._saf_lister = prev_saf_lister
            ffmpeg_bridge._saf_materializer = prev_materializer
            ffmpeg_bridge._content_uri_resolver = prev_resolver
            shutil.rmtree(tmp_dir, ignore_errors=True)

        kotlin_dir = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android")
        with open(os.path.join(kotlin_dir, "StorageHelper.kt"), encoding="utf-8") as sf:
            kt_storage = sf.read()
        self.assertIn("fun resolveContentUriMetaJson", kt_storage)
        with open(os.path.join(kotlin_dir, "AndroidHostBridge.kt"), encoding="utf-8") as hf:
            kt_bridge = hf.read()
        self.assertIn("fun resolveContentUriMetaJson", kt_bridge)
        with open(os.path.join(kotlin_dir, "MainActivity.kt"), encoding="utf-8") as mf:
            kt_main = mf.read()
        for token in (
            "Unexpected EOF while reading audio stream",
            "Premature online stream EOF",
            "private, max-age=120",
        ):
            self.assertIn(token, kt_main)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as fh:
            mob_html = fh.read()
        for token in (
            "Boolean(App.player.playing || App.player.loadingTrackKey)",
            "withStreamQueryParam",
            "_localRetryAttempted",
            "Unable to play local audio file",
            "25 * 1024 * 1024",
        ):
            self.assertIn(token, mob_html)

    def test_v180_lyrics_perfect_sync_sylt_uslt_and_offset_persistence(self):
        """Verify v1.8.0 LRCLIB duration ranking, intro-silence calibration, SYLT/USLT/FLAC tags, and /api/save_lyrics_offset."""
        import mobile_server_bridge
        from lyrics_service import LyricsService
        from mutagen.id3 import ID3
        from mutagen.flac import FLAC
        from unittest.mock import patch, MagicMock

        # 1. LRC [offset:+ms] parsing & timestamp shifting
        parsed = LyricsService.parse_lrc("[offset:+500]\n[00:10.00]Line A\n[00:20.00]Line B")
        self.assertEqual(parsed[0]["time"], 10.5)
        self.assertEqual(LyricsService.parse_lrc(LyricsService.shift_lrc_timestamps("[offset:+500]\n[00:10.00]Line A", -1.5))[0]["time"], 9.0)

        # 2. LRCLIB search ranking skips slow/plain mismatch and selects synced exact-duration hit
        resp_404 = MagicMock()
        resp_404.status_code = 404
        resp_search = MagicMock()
        resp_search.status_code = 200
        resp_search.json.return_value = [
            {"trackName": "Anthem (Slowed)", "artistName": "Artist", "duration": 265, "syncedLyrics": "[00:05.00]Slow"},
            {"trackName": "Anthem", "artistName": "Artist", "duration": 210, "plainLyrics": "Plain only", "syncedLyrics": ""},
            {"trackName": "Anthem", "artistName": "Artist", "duration": 210, "plainLyrics": "Studio", "syncedLyrics": "[00:08.00]Right cut"},
        ]
        with patch("lyrics_service.requests.get", side_effect=[resp_404, resp_search]):
            res = LyricsService.fetch_lyrics("Anthem", "Artist", duration_sec=210)
        self.assertIsNotNone(res)
        self.assertIn("[00:08.00]Right cut", res["synced"])

        # 3. MP3 ID3v2.3 writes SYLT + empty-desc USLT + TXXX tags & calibrates leading silence
        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v180_lyr_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            mp3_path = os.path.join(music_dir, "Calibrated - Artist.mp3")
            with open(mp3_path, "wb") as f:
                f.write((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 4)

            with patch.object(LyricsService, "measure_audio_duration_float", return_value=214.0), \
                 patch.object(
                     LyricsService,
                     "fetch_lyrics_with_meta",
                     return_value=(
                         {"plain": "Verse one\nChorus", "synced": "[00:04.00]Verse one\n[00:12.00]Chorus", "source": "LRCLIB"},
                         {"matched_duration": 210.0},
                     ),
                 ):
                ok = LyricsService.embed_lyrics_to_audio(
                    mp3_path,
                    title="Calibrated",
                    artist="Artist",
                    save_lrc_file=True,
                    embed_tags=True,
                    leading_silence_fn=lambda _p: 3.5,
                )
            self.assertTrue(ok)
            tags = ID3(mp3_path)
            self.assertTrue(any((getattr(f, "desc", None) == "") for f in tags.getall("USLT")))
            sylt = tags.getall("SYLT")
            self.assertEqual(len(sylt), 1)
            self.assertEqual(sylt[0].text[0], ("Verse one", 7500))

            # 4. /api/save_lyrics_offset bakes permanent sync adjustment into MP3 & .lrc
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            status, save_res = router.dispatch_api(
                "POST",
                "/api/save_lyrics_offset",
                json.dumps({"file_path": mp3_path, "offset_sec": -1.5}),
            )
            self.assertEqual(status, 200)
            self.assertTrue(save_res["success"])
            self.assertIn("[00:09.00]Verse one", save_res["synced"])
            self.assertEqual(ID3(mp3_path).getall("SYLT")[0].text[0], ("Verse one", 9000))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # 5. Kotlin, Android UI, and Desktop UI checks
        kt_bridge_path = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "AndroidHostBridge.kt")
        with open(kt_bridge_path, encoding="utf-8") as hf:
            self.assertIn("fun detectLeadingSilenceSec", hf.read())
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for token in (
            'id="lyrOffsetFineDownBtn"',
            'id="lyrOffsetSaveBtn"',
            "startLyricRaf",
            "metaMatch[1].toLowerCase() === 'offset'",
        ):
            self.assertIn(token, mob_html)
        self.assertNotIn("effectiveSec + 0.25", mob_html)

    def test_v181_discover_recommendations_playlists_eq_and_mobile_ui(self):
        """Verify Android v1.8.4 Discover, Recommendations, persistent playlists, router endpoints, version bump & mobile UI."""
        from unittest.mock import MagicMock, patch
        from version import __version__

        self.assertEqual(__version__, "1.8.5")

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v181_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            # 1. Persistent user playlists via BeatVaultLocalRouter (GET + POST)
            pl_payload = {
                "playlists": [
                    {
                        "id": "pl_mobile_1",
                        "name": "Gym Rush",
                        "description": "High BPM offline + cloud",
                        "tracks": [
                            {
                                "id": "m_1",
                                "title": "Starboy",
                                "artist": "The Weeknd",
                                "duration_sec": 230,
                                "source_url": "https://music.example/starboy",
                            }
                        ],
                    }
                ]
            }
            status, saved = router.dispatch_api("POST", "/api/save_user_playlists", json.dumps(pl_payload))
            self.assertEqual(status, 200)
            self.assertTrue(saved["success"])
            self.assertEqual(saved["count"], 1)

            # Recreate API instance to confirm disk persistence across restarts
            api2 = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router2 = BeatVaultLocalRouter(api=api2, static_root=MOBILE_GUI_DIR)
            status2, loaded = router2.dispatch_api("GET", "/api/get_user_playlists", "")
            self.assertEqual(status2, 200)
            self.assertTrue(loaded["success"])
            self.assertEqual(loaded["playlists"][0]["name"], "Gym Rush")
            self.assertEqual(loaded["playlists"][0]["description"], "High BPM offline + cloud")
            self.assertEqual(loaded["playlists"][0]["tracks"][0]["duration_sec"], 230)

            # 2. Discover & Recommendations endpoints via POST and GET
            mock_search = MagicMock(status_code=200)
            mock_search.json.return_value = {
                "results": [
                    {
                        "trackId": 555,
                        "trackName": "Aaja Ve",
                        "artistName": "AP Dhillon",
                        "collectionName": "Single",
                        "primaryGenreName": "Punjabi Pop",
                        "trackTimeMillis": 195000,
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
                        "previewUrl": "https://example.com/p.m4a",
                    }
                ]
            }
            with patch("discover_service.requests.get", return_value=mock_search):
                d_st, d_res = router2.dispatch_api(
                    "POST",
                    "/api/discover_music",
                    json.dumps({"query": "", "category": "desi", "limit": 12, "region": "in"}),
                )
                self.assertEqual(d_st, 200)
                self.assertTrue(d_res["success"])
                self.assertEqual(d_res["region"], "in")
                self.assertEqual(d_res["tracks"][0]["title"], "Aaja Ve")

                g_st, g_res = router2.dispatch_api("GET", "/api/discover_music?category=pop&region=us&limit=5", "")
                self.assertEqual(g_st, 200)
                self.assertTrue(g_res["success"])

                r_st, r_res = router2.dispatch_api(
                    "POST",
                    "/api/get_recommendations",
                    json.dumps({"seed_artists": ["AP Dhillon"], "region": "in", "limit": 8, "variation": 1}),
                )
                self.assertEqual(r_st, 200)
                self.assertTrue(r_res["success"])
                self.assertEqual(r_res["reason"], "Inspired by AP Dhillon")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # 3. Android Gradle version bump check
        gradle_path = os.path.join(ANDROID_DIR, "app", "build.gradle.kts")
        with open(gradle_path, encoding="utf-8") as gf:
            gradle_src = gf.read()
        self.assertIn("versionCode = 192", gradle_src)
        self.assertIn('versionName = "1.8.5"', gradle_src)

        # 4. Android mobile UI tokens (Home, Discover spotlight, Playlists mosaic, 5-band EQ curve, variation, zero window.prompt)
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        self.assertNotIn("window.prompt(", mob_html)
        for token in (
            'id="view-home" class="view-panel active"',
            'id="view-discover"',
            'id="view-playlist"',
            'id="headerSettingsBtn"',
            'id="ingestInspectBanner"',
            'id="homeInspectResumeBanner"',
            'id="insBackIngestBtn"',
            'id="insClearLoadedBtn"',
            'id="addToPlaylistDialog" closedby="any"',
            'id="playlistFormDialog" closedby="any"',
            'id="equalizerDialog" closedby="any"',
            'id="npDownloadBtn"',
            'id="npEqBtn"',
            'id="homeRefreshForYouBtn"',
            'id="discoverSpotlight"',
            'id="discoverSourceBadge"',
            'id="eqCurveSvg"',
            ".pl-mosaic-2x2",
            ".media-tile-more-btn",
            ".media-tile-reason",
            "--slider-progress",
            "upNextQueue",
            "ANDROID v1.8.5",
        ):
            self.assertIn(token, mob_html, f"Expected Android v1.8.4 token missing: {token}")

    def test_v182_android_mini_player_eq_dsp_and_region_isolation(self):
        """Verify Android mini-player narrow layout, 5-Band EQ DSP/CORS wiring, and strict regional discover sync."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            '<audio id="audioEl" crossorigin="anonymous"',
            ".mini-controls-row",
            "@media (max-width: 380px)",
            "trendingTracks: []",
            "loadHomeTrendingMobile",
            "EQ_FREQS = [85, 250, 950, 3500, 10000]",
            "createDynamicsCompressor",
            "setTargetAtTime",
            'min="-12" max="12"',
            "Math.max(-12, Math.min(12",
            "isSameOriginUrl || deckAlreadyWired",
            "activateEqIfAudioReady(",
        ):
            self.assertIn(token, mob_html, f"Expected Android v1.8.4 follow-up token missing: {token}")

        # Verify mirrored Android discover_service.py has localized genres and zero 'us' fallback
        desktop_ds = os.path.join(os.path.dirname(ANDROID_DIR), "discover_service.py")
        android_ds = os.path.join(PYTHON_SRC_DIR, "discover_service.py")
        with open(desktop_ds, encoding="utf-8") as df, open(android_ds, encoding="utf-8") as af:
            d_src = df.read()
            a_src = af.read()
        self.assertEqual(d_src, a_src, "Desktop and Android discover_service.py must stay synchronized")
        self.assertIn("_REGIONAL_GENRE_QUERIES", a_src)
        self.assertNotIn('self._fetch_rss_trending("us"', a_src)

    def test_v182_android_discover_and_library_ux_upgrades(self):
        """Verify Android Discover shuffle/unarchived/spotlight and Library grid/ratio/counts/duration UX."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            'id="discoverShuffleBtn"',
            'id="discoverHideSavedBtn"',
            ".discover-spotlight-bg",
            "isTrackInMobileVault",
            'id="libRatioMp3"',
            'id="libRatioFlac"',
            'id="libRatioLegend"',
            'id="libViewToggleBtn"',
            'id="libStatusRow"',
            'id="libInlineResetBtn"',
            'data-lib-count="all"',
            'data-lib-count="favorites"',
            'data-lib-count="flac"',
            'data-lib-count="lyrics"',
            'data-lib-count="playlists"',
            '<option value="duration">Longest</option>',
            ".lib-grid-card",
            "#libraryList.is-grid",
            "#libraryList > li:nth-child(n+7)",
            "#discoverTrackList > li:nth-child(n+7)",
            "formatTotalPlaytime(",
        ):
            self.assertIn(token, mob_html, f"Expected Android Discover/Library UX token missing: {token}")

    def test_v182_full_stack_mobile_and_native_audit_hardening(self):
        """Verify end-to-end Mobile/Android audit fixes across Python backend, Kotlin native shell, and mobile_gui."""
        from platform_service import PlatformService
        from discover_service import DiscoverService

        ps = PlatformService()
        self.assertEqual(ps.detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertNotEqual(ps.detect_platform("https://evil.com/?youtube.com/watch?v=1"), "youtube")
        self.assertEqual(DiscoverService._canonical_title('केसरिया (From "Brahmastra")'), "केसरिया")
        self.assertEqual(DiscoverService._canonical_title("아이유 (Slowed + Reverb)"), "아이유")

        # Bridge path sandbox enforces allowed media extensions even inside permitted vault folder
        with tempfile.TemporaryDirectory() as tmp:
            class _MockApi:
                _app_files_dir = tmp

                def get_default_folder(self_inner):
                    return tmp

                def get_settings(self_inner):
                    return {"settings": {"destination_folder": tmp}}

            mock_api = _MockApi()
            self.assertFalse(mobile_server_bridge._is_path_allowed(mock_api, os.path.join(tmp, "secrets.json")))
            self.assertTrue(mobile_server_bridge._is_path_allowed(mock_api, os.path.join(tmp, "Song.mp3")))

        def read_rel(*parts):
            with open(os.path.join(ANDROID_DIR, *parts), encoding="utf-8") as rf:
                return rf.read()

        # Kotlin native shell & manifest hardening checks
        media_svc = read_rel("app", "src", "main", "java", "com", "beatvault", "android", "MediaPlaybackService.kt")
        for token in ("AudioManager", "ACTION_AUDIO_BECOMING_NOISY", "MediaSessionCompat", "stopServiceCleanly"):
            self.assertIn(token, media_svc)

        storage_kt = read_rel("app", "src", "main", "java", "com", "beatvault", "android", "StorageHelper.kt")
        self.assertGreaterEqual(storage_kt.count("RELATIVE_PATH} = ? OR"), 2)
        self.assertIn('"$cleanExpectedRel/%"', storage_kt)

        main_kt = read_rel("app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt")
        for token in ("bgExecutor", "isPublicHttpsUrl", r"^bytes=(\d*)-(\d*)$"):
            self.assertIn(token, main_kt)

        file_paths_xml = read_rel("app", "src", "main", "res", "xml", "file_paths.xml")
        self.assertIn("app_internal_music", file_paths_xml)

        manifest_xml = read_rel("app", "src", "main", "AndroidManifest.xml")
        self.assertIn("uiMode|density|fontScale", manifest_xml)

        # Mobile frontend HTML/CSS/JS audit fixes
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for token in (
            "--border-strong:",
            "--radius-xl:",
            ".muted-txt",
            'href="#main-content"',
            'class="icon-btn bv-nav-trigger"',
            'id="npQueueSheet" class="np-queue-sheet hidden" aria-labelledby="npQueueHeading" inert',
            "sanitizeCssBgUrl",
            "_BV_UNICODE_STRIP_RE",
            "\\p{M}",
            "App._ingestBusy",
            "App._pollInFlight",
            "canPatchInPlace",
            "Object.assign({}, t, { index: i + 1, selected: i === 0",
            "'confirmResetDialog'",
            "_syncLyricRafState",
            "#libraryList .track-row.playing",
            "bustedRetrySrc",
        ):
            self.assertIn(token, mob_html, f"Expected Android audit hardening token missing: {token}")
        self.assertNotIn("#libraryTrackList", mob_html)
        self.assertNotIn("stashedState", mob_html)

    def test_v182_mobile_playlists_discover_eq_hardening(self):
        """Verify Mobile v1.8.3 Playlist CRUD/delete-confirm/return-nav, Discover, and 5-Band EQ touch hardening."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            "sanitizeMobilePlaylistTrack",
            "playlistReturnView",
            "pendingDeletePlaylistId",
            'id="plExploreLibraryBtn"',
            "options.batchTitle",
            "touch-action: none;",
            "minmax(136px, 1fr)",
            "topOrigRank",
            "trendingError",
            "App.eq.connectFailed",
            'data-lib-count="playlists"',
            'id="plHeroBg"',
            "media-tile-more-btn::after",
            'id="plOfflineBarFill"',
            'id="homePlaylistsCountPill"',
            'id="discoverClearQueryBtn"',
            'id="plReorderBtn"',
            "moveMobilePlaylistTrack(",
            "createHomeSkeletonTiles(",
            "Added ✓",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.3 tab/playlist fix token missing: {token}")

    def test_v182_android_mediastore_cover_cache_native_uri_fallback_and_draggable_queue(self):
        """Verify Public Music MediaStore cover_cache keying, native URI cover extraction fallback, and draggable queue."""
        from unittest.mock import MagicMock
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

        # 1. Downloading into Public Music (custom_tree_uri="") must cache cover under BOTH ms_uri and local path
        ms_uri = "content://media/external/audio/media/9911"
        saved_cover_keys = []

        def _fake_convert_mp3(inp, out, codec, br):
            with open(out, "wb") as fh:
                fh.write(make_minimal_mp3_bytes())
            return True

        ffmpeg_bridge.set_android_ffmpeg_runner(_fake_convert_mp3)
        ffmpeg_bridge.set_android_mediastore_exporter(lambda fp, title, artist, album, tree, sub: ms_uri)
        try:
            track = {
                "id": "dl_ms_cov",
                "title": "Public Song",
                "artist": "Public Artist",
                "album": "Public Album",
                "cover_url": "https://i.ytimg.com/vi_webp/abc123xyz/maxresdefault.webp",
            }
            worker = DownloadWorker(
                tracks=[track],
                destination_folder=self.music_dir,
                export_public_music=True,
                custom_tree_uri="",
                public_subfolder="BeatVault",
                embed_lyrics=False,
                save_lrc_file=False,
                on_cover_ready=lambda k, data, mime: (
                    saved_cover_keys.append(k),
                    api.save_cached_cover(k, data, mime),
                ),
            )
            fake_jpg = MagicMock(status_code=200, content=MINIMAL_PNG, headers={"Content-Type": "image/png"})
            with patch.object(worker, "_smart_find_source_candidates", return_value=["https://yt.example/watch?v=1"]), \
                 patch.object(worker, "_check_connectivity", return_value=True), \
                 patch("downloader.yt_dlp.YoutubeDL") as mock_ydl, \
                 patch("downloader.requests.get", return_value=fake_jpg) as mock_art_get:
                def fake_ydl_dl(urls, download=True, **kwargs):
                    outtmpl = mock_ydl.call_args.args[0]["outtmpl"].replace("%(ext)s", "m4a")
                    with open(outtmpl, "wb") as rf:
                        rf.write(b"raw")
                    return {"thumbnail": "https://i.ytimg.com/vi_webp/abc123xyz/hqdefault.webp"}
                mock_ydl.return_value.__enter__.return_value.extract_info.side_effect = fake_ydl_dl
                worker.run()
            self.assertIn(ms_uri, saved_cover_keys)
            hit = api.get_cached_cover(ms_uri)
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0], MINIMAL_PNG)
            # vi_webp should normalize cleanly to JPEG sibling
            art_urls = [c.args[0] for c in mock_art_get.call_args_list]
            self.assertTrue(any("/vi/abc123xyz/" in u and u.endswith(".jpg") for u in art_urls), f"Expected /vi/...jpg, got {art_urls}")
        finally:
            ffmpeg_bridge.set_android_ffmpeg_runner(None)
            ffmpeg_bridge.set_android_mediastore_exporter(None)

        # 2. Native URI extractor resolves content:// MediaStore cover without full-file saf_cache copy
        legacy_ms_uri = "content://media/external/audio/media/8844"
        ffmpeg_bridge._mediastore_querier = lambda sub: [{
            "uri": legacy_ms_uri,
            "name": "Legacy Public - Singer.mp3",
            "mime_type": "audio/mpeg",
            "size_bytes": 4096,
            "last_modified_ms": 1700000000000,
            "title": "Legacy Public",
            "artist": "Singer",
        }]
        ffmpeg_bridge.set_uri_cover_extractor(lambda u: (MINIMAL_PNG, "image/png") if u == legacy_ms_uri else None)
        try:
            st, body = router.dispatch_api(
                "POST",
                "/api/resolve_missing_cover",
                json.dumps({"file_path": legacy_ms_uri, "title": "Legacy Public", "artist": "Singer"}),
            )
            self.assertEqual(st, 200)
            self.assertTrue(body["found"])
            self.assertEqual(body["source"], "native")
            cov_st, cov_mime, cov_bytes = router.get_cover_payload(legacy_ms_uri)
            self.assertEqual(cov_st, 200)
            self.assertEqual(cov_mime, "image/png")
            self.assertEqual(cov_bytes, MINIMAL_PNG)
        finally:
            ffmpeg_bridge.set_uri_cover_extractor(None)
            ffmpeg_bridge._mediastore_querier = None

        # 3. Kotlin native extractor & Mobile UI draggable queue + global cover fallback tokens
        android_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(android_root, "app", "src", "main", "java", "com", "beatvault", "android", "AndroidHostBridge.kt"), encoding="utf-8") as kf:
            bridge_kt = kf.read()
        self.assertIn("fun extractUriCoverJson(", bridge_kt)
        self.assertIn("MediaMetadataRetriever", bridge_kt)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MediaPlaybackService.kt"), encoding="utf-8") as msf:
            media_svc_latest = msf.read()
        self.assertIn("ACTION_AUDIO_BECOMING_NOISY", media_svc_latest)
        # Ensure MediaPlaybackService does not call requestAudioFocus() against WebView's <audio>
        # or dispatch pause on AUDIOFOCUS_LOSS (prevents 1s auto-pause loop on resume/play).
        cmd_slice = media_svc_latest[media_svc_latest.index("override fun onStartCommand"):media_svc_latest.index("private fun requestAudioFocus")]
        self.assertNotIn("requestAudioFocus()", cmd_slice)
        focus_line = [ln for ln in media_svc_latest.splitlines() if "private val focusChangeListener" in ln]
        self.assertTrue(focus_line and 'dispatch("pause")' not in focus_line[0])

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for token in (
            ".npq-drag-handle",
            ".bv-queue-row",
            "moveUpNextTrackTo(",
            "moveContextQueueTrackTo(",
            "attachNpQueueDragHandlers(",
            "installGlobalCoverFallback(",
            "/api/resolve_missing_cover",
            "min-width: 144px;",
            "max-width: 144px;",
            "repeat(2, minmax(0, 1fr))",
            "_lastAndroidNotifSig",
            "scrollChipIntoHorizontalView",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.3 cover/draggable queue token missing: {token}")

        # Ensure renderDiscoverRegionChips never calls scrollIntoView (which scrolls window to Made For You on launch)
        chips_fn = mob_html[mob_html.index("function renderDiscoverRegionChips()"):mob_html.index("function addDiscoverHistory(")]
        self.assertNotIn("scrollIntoView", chips_fn)

    def test_v183_mobile_live_spectrum_and_tabs_hardening(self):
        """Verify Mobile v1.8.3 live FFT spectrum analyser for online streams, Home offline priority, Playlists/Up Next fixes & MainActivity routing."""
        from unittest.mock import MagicMock, patch

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            "isSameOriginCorsAudio(",
            "getMobileLiveSpectrumBands(",
            "an.fftSize = 512;",
            "targetRatio = App.eq.enabled ? 4 : 1",
            "playMobileUpNextAt(",
            'id="homeOfflineBanner"',
            'id="homeOfflineRetryBtn"',
            'id="discoverSavePlaylistBtn"',
            'id="npQueueSavePlaylistBtn"',
            'id="settingsOpenEqBtn"',
            'id="libVaultAnalytics"',
            "bv_deleted_playlist_ids_v1",
            "bv_discover_hide_saved_v1",
            "force_refresh: Boolean(o.forceRefresh)",
            "if (res && res.empty_results)",
            "[0, 1, 1, 0]",
            "listEntries = hasSpotlight ? visibleEntries.slice(1)",
            "if (App.view === 'inspector') {\n          switchView('ingest');",
            ".home-feed-stack.is-offline",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.3 spectrum/tabs token missing: {token}")

        # Kotlin MainActivity routes get_online_stream_url through slow background executor
        kt_main_path = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt")
        with open(kt_main_path, encoding="utf-8") as kf:
            kt_main = kf.read()
        self.assertIn('cleanRoute == "/api/get_online_stream_url"', kt_main)

        # Router /api/discover_music honors force_refresh and empty_results cleanly
        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
        mock_res = {"success": True, "tracks": [], "empty_results": True, "title": 'Search: "none"'}
        with patch.object(api._discover_service, "discover_music", return_value=mock_res) as mock_disc:
            st, body = router.dispatch_api(
                "POST",
                "/api/discover_music",
                json.dumps({"query": "none", "category": "trending", "region": "us", "force_refresh": True}),
            )
            self.assertEqual(st, 200)
            self.assertTrue(body["empty_results"])
            mock_disc.assert_called_once()
            _, kwargs = mock_disc.call_args
            self.assertTrue(kwargs.get("force_refresh"))

    def test_v184_mobile_priorities_1_to_4_dual_deck_resume_radio_shuffle(self):
        """Verify Mobile v1.8.4 Dual-Deck Audio, Session Resume, Time Mix, Song Radio, Autoplay & Smart Shuffle/History."""
        from unittest.mock import patch

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        self.assertNotIn('id="npRadioBtn"', mob_html)
        for token in (
            'id="audioElB"',
            'id="homeTimeMixCard"',
            'id="homeTimeMixList"',
            'id="homeRefreshTimeMixBtn"',
            'id="homePlayTimeMixBtn"',
            'id="setCrossfade"',
            'id="setCrossfadeVal"',
            'id="setGapless"',
            'id="setAutoplayRadio"',
            'id="npQueueAutoplayBtn"',
            'id="tmRadioBtn"',
            "connectMobileDeck(",
            "setMobileDeckGain(",
            "applyMobileDeckGain(",
            "fadeInAndPlayMobile(",
            "prebufferMobileStandbyDeck(",
            "executeMobileDeckTransition(",
            "saveMobileSessionState(",
            "restoreMobileSessionState(",
            "bv_mobile_playback_session_v1",
            "loadTimeOfDayMix(",
            "startSongRadio(",
            "maybeAutoBuildMobileVibeQueue(",
            "triggerMobileEndlessAutoplay(",
            "smartShuffleTracks(",
            "getMobilePrimaryArtist(",
            "Session History (",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.4 Priority 1-4 token missing: {token}")

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

        save_st, save_body = router.dispatch_api(
            "POST",
            "/api/save_settings",
            json.dumps({"settings": {"crossfade_sec": 20, "gapless_enabled": False, "autoplay_radio": False}}),
        )
        self.assertEqual(save_st, 200)
        self.assertTrue(save_body["success"])
        s = api.get_settings()["settings"]
        self.assertEqual(s["crossfade_sec"], 12)
        self.assertFalse(s["gapless_enabled"])
        self.assertFalse(s["autoplay_radio"])

        neg_st, _ = router.dispatch_api(
            "POST",
            "/api/save_settings",
            json.dumps({"settings": {"crossfadeSec": -5, "gaplessEnabled": True, "autoplayRadio": True}}),
        )
        self.assertEqual(neg_st, 200)
        s2 = api.get_settings()["settings"]
        self.assertEqual(s2["crossfade_sec"], 0)
        self.assertTrue(s2["gapless_enabled"])
        self.assertTrue(s2["autoplay_radio"])

        sample_tracks = [
            {"id": "m1", "title": "Midnight Pulse", "artist": "Aurora Synth", "album": "Dawn", "genre": "Electronic", "cover_url": "", "duration_sec": 205},
            {"id": "m2", "title": "City Lights", "artist": "Velvet Echo", "album": "Nights", "genre": "Pop", "cover_url": "", "duration_sec": 190},
        ]
        with patch.object(api._discover_service, "get_recommendations", return_value={"success": True, "tracks": sample_tracks, "reason": "Mock"}):
            tm_st, tm_body = router.dispatch_api(
                "POST",
                "/api/get_time_of_day_mix",
                json.dumps({"seed_artists": ["Aurora Synth"], "limit": 10, "region": "in", "hour": 22}),
            )
            self.assertEqual(tm_st, 200)
            self.assertTrue(tm_body["success"])
            self.assertEqual(tm_body["mix_key"], "night")

            sr_st, sr_body = router.dispatch_api(
                "POST",
                "/api/get_song_radio",
                json.dumps({"seed_title": "Midnight Pulse", "seed_artist": "Aurora Synth", "limit": 10, "region": "in"}),
            )
            self.assertEqual(sr_st, 200)
            self.assertTrue(sr_body["success"])
            self.assertIn("Midnight Pulse", sr_body["radio_title"])

    def test_v184_mobile_priorities_5_to_8_and_audit_fixes(self):
        """Verify Mobile v1.8.4 Priority 1-4 audit fixes, discover_service mirror sync, and Priority 5-8 UI/store logic."""
        import hashlib

        desktop_disc = os.path.join(os.path.dirname(ANDROID_DIR), "discover_service.py")
        android_disc = os.path.join(PYTHON_SRC_DIR, "discover_service.py")
        with open(desktop_disc, "rb") as f1, open(android_disc, "rb") as f2:
            self.assertEqual(
                hashlib.sha256(f1.read()).hexdigest(),
                hashlib.sha256(f2.read()).hexdigest(),
                "discover_service.py must remain synced between Desktop and Android",
            )

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            # Priority 1-4 audit fixes
            "invalidateMobileStandbyPreload(",
            "isSameOriginCorsAudio(",
            "stopMobileDeckQuietly(",
            # Priority 5: Universal Fuzzy Search Dialog
            'id="unifiedSearchDialog"',
            'id="headerSearchBtn"',
            "openUnifiedSearchDialog(",
            "mobileFuzzyScore(",
            # Priority 6: Full Playlist Power-Tools
            'id="plDuplicateDialog"',
            'id="plToolbarCard"',
            'id="plTrackSearchInput"',
            'id="plTrackSortSelect"',
            'id="plSelectModeBtn"',
            'id="plBulkBar"',
            'id="pfCoverFileInput"',
            'id="pfDescInput"',
            # Priority 7: Permanent AMOLED Black, Compact Density, Swipe & Pull-to-Refresh
            'data-amoled="true"',
            'id="setCompactDensity"',
            'id="libDensityToggleBtn"',
            'id="pullRefreshPill"',
            "bindMiniPlayerSwipe",
            "bindPullToRefresh",
            # Priority 8: On-Device Vault Wrapped Insights
            'id="insightsDialog"',
            'id="homeWrappedBtn"',
            "openInsightsDialog(",
            "recordMobilePlayProgress(",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.4 Priority 5-8 / audit token missing: {token}")
        self.assertNotIn('id="setAmoledMode"', mob_html)

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

        save_st, save_body = router.dispatch_api(
            "POST",
            "/api/save_settings",
            json.dumps({"settings": {"amoled_mode": False, "compact_density": True}}),
        )
        self.assertEqual(save_st, 200)
        self.assertTrue(save_body["success"])
        s = api.get_settings()["settings"]
        self.assertTrue(s.get("amoled_mode"))
        self.assertTrue(s.get("compact_density"))

        rst_st, rst_body = router.dispatch_api("POST", "/api/reset_settings", "{}")
        self.assertEqual(rst_st, 200)
        self.assertTrue(rst_body["success"])
        s_def = api.get_settings()["settings"]
        self.assertTrue(s_def.get("amoled_mode"))
        self.assertFalse(s_def.get("compact_density"))

        pl_payload = {
            "playlists": [
                {
                    "id": "m_pl_1",
                    "name": "Gym Rush",
                    "description": "High tempo vault tracks",
                    "cover_url": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
                    "tracks": [
                        {"title": "Pulse", "artist": "Neuro", "duration_sec": 195, "addedAt": 1700000055555}
                    ],
                }
            ]
        }
        sp_st, sp_body = router.dispatch_api("POST", "/api/save_user_playlists", json.dumps(pl_payload))
        self.assertEqual(sp_st, 200)
        self.assertTrue(sp_body["success"])
        gp_st, gp_body = router.dispatch_api("GET", "/api/get_user_playlists", "")
        self.assertEqual(gp_st, 200)
        pls = gp_body.get("playlists", [])
        self.assertEqual(len(pls), 1)
        self.assertEqual(pls[0].get("cover_url"), "data:image/jpeg;base64,/9j/4AAQSkZJRg==")
        self.assertEqual(pls[0]["tracks"][0].get("addedAt"), 1700000055555)

    def test_v184_mobile_priority_1_to_8_audit_regressions(self):
        """Regression checks for Mobile Priority 1-8 end-to-end scan fixes."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        # Priority 1: crossfade reset to 0 in loadAndPlayCurrent & togglePlay active-fade guard
        self.assertNotIn("App.player._crossfadeTriggeredSeq = mySeq;", mob_html)
        self.assertIn("App.player._crossfadeTriggeredSeq = 0;", mob_html)
        self.assertIn("if (audioEl.paused || !App.player.playing)", mob_html)

        # Priority 2 & 3: pending resume position preservation & autoplay seq race guard & radio standby invalidation
        self.assertIn("var effPosSec = hasSrc", mob_html)
        self.assertIn("if (seqAtStart !== App.player.loadSeq || App.settings.autoplayRadio === false) return false;", mob_html)

        # Priority 5, 6, 7 & 8: styled search rows/badges, playlist cover safety & index remapping, swipe button exclusion
        self.assertNotIn("btn.className = 'track-card';", mob_html)
        self.assertNotIn("'badge-pill", mob_html)
        self.assertIn("btn.className = 'bv-search-res-row';", mob_html)
        self.assertIn("isSafeMobilePlaylistCoverUrl(", mob_html)
        self.assertIn("if (e.target && e.target.closest('.mini-controls-row')) { tracking = false; return; }", mob_html)
        self.assertIn("App._insightsSession = null;", mob_html)

    def test_v184_mobile_priorities_9_and_10_lyric_cards_and_virtualization(self):
        """Verify Mobile v1.8.4 Priority 9 (Lyric Cards + Native Share) & Priority 10 (Virtualization + Blur-Up)."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            'id="lyrShareCardBtn"',
            'id="lyricCardDialog"',
            'id="lcPreviewCanvas"',
            'id="lcLinesList"',
            'id="lcShareBtn"',
            'id="lcSavePngBtn"',
            "openMobileLyricCardDialog",
            "shareMobileLyricCard",
            "saveMobileLyricCardPng",
            "BeatVaultAndroid.shareImageDataUrl",
            "MobileVirtualList",
            ".bv-virt-spacer",
            ".bv-cover-blur",
            "maybeAutoBuildMobileVibeQueue",
            "Auto Vibe Queue",
            "openNpQueueSheet",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.4 Priority 9-10 token missing: {token}")

        java_dir = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android")
        with open(os.path.join(java_dir, "StorageHelper.kt"), encoding="utf-8") as sf:
            storage_kt = sf.read()
        self.assertIn("fun shareImageDataUrl(context: Context, dataUrl: String, title: String): Boolean", storage_kt)
        self.assertIn('"data:image/png;base64,"', storage_kt)
        self.assertIn("0x89.toByte()", storage_kt)
        self.assertIn('"image/png"', storage_kt)
        self.assertIn(".fileprovider", storage_kt)

        with open(os.path.join(java_dir, "MainActivity.kt"), encoding="utf-8") as kf:
            main_kt = kf.read()
        self.assertIn("fun shareImageDataUrl(dataUrl: String, title: String): Boolean", main_kt)
        self.assertIn("if (!trustedAppOriginLoaded) return false", main_kt)
        self.assertIn("StorageHelper.shareImageDataUrl(this@MainActivity, dataUrl, title)", main_kt)

    def test_v184_mobile_queue_45_prefetch_20s_settings_eq_insights_and_cover_404(self):
        """Regression checks for Mobile Queue 45+, 20s Pre-fetch, EQ sync, Insights flush & SAF cover extraction."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            "var targetUpcoming = 45;",
            "var prefetchLeadSec = dur > 52 ? 45.0 : Math.max(8, dur * 0.72);",
            'id="headerInsightsBtn"',
            'id="homeWrappedTeaser"',
            'id="settingsEqBadge"',
            'id="mobileSettingsSaveBadge"',
            'data-ins-period="today"',
            "function flushMobileInsightsSession(reason)",
            "function getMobileInsightTrackKey(trackOrEv)",
            "function splitMobileInsightArtists(raw)",
            "async function shareMobileWrappedCard()",
            "function syncSettingsControlsFromState()",
            "function scheduleMobileEqBackendSync()",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile v1.8.4 upgrade token missing: {token}")

        # Ensure old 30s freeze bug expression is gone
        self.assertNotIn("Math.round((Number(curEvt.sec) || 0) + clampedDt)", mob_html)

        # Equalizer backend persistence & reset check
        tmp = tempfile.mkdtemp(prefix="bv_mob_v184_eq_")
        try:
            app_files_dir = os.path.join(tmp, "files")
            music_dir = os.path.join(tmp, "music")
            os.makedirs(app_files_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(
                app_files_dir=app_files_dir,
                default_music_dir=music_dir,
            )
            save_res = api.save_settings({
                "equalizer": {
                    "enabled": True,
                    "preset": "bass",
                    "gains": [9, 6, 0, -2, 24],
                }
            })
            self.assertTrue(save_res.get("success"))
            eq = save_res["settings"]["equalizer"]
            self.assertTrue(eq["enabled"])
            self.assertEqual(eq["preset"], "bass")
            self.assertEqual(eq["gains"], [9.0, 6.0, 0.0, -2.0, 12.0])

            rst_res = api.reset_settings()
            self.assertTrue(rst_res.get("success"))
            self.assertFalse(rst_res["settings"]["equalizer"]["enabled"])
            self.assertEqual(rst_res["settings"]["equalizer"]["preset"], "flat")
            self.assertEqual(rst_res["settings"]["equalizer"]["gains"], [0, 0, 0, 0, 0])

            # Cover 404 on missing path + SAF cover extraction before resolving readable path
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            st_404, mime_404, _ = router.get_cover_payload("/nonexistent/song.mp3")
            self.assertEqual(st_404, 404)
            self.assertEqual(mime_404, "application/json")

            tiny_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
            with patch.object(mobile_server_bridge.ffmpeg_bridge, "extract_uri_cover_bytes", return_value=(tiny_jpeg, "image/jpeg")) as mock_ext, \
                 patch.object(router, "resolve_readable_path") as mock_res:
                st_saf, mime_saf, body_saf = router.get_cover_payload("content://com.android.externalstorage.documents/tree/test")
                self.assertEqual(st_saf, 200)
                self.assertEqual(mime_saf, "image/jpeg")
                self.assertEqual(body_saf, tiny_jpeg)
                mock_ext.assert_called_once()
                mock_res.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        # Native Kotlin bridges parity check
        java_dir = os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android")
        with open(os.path.join(java_dir, "StorageHelper.kt"), encoding="utf-8") as sf:
            storage_kt = sf.read()
        self.assertIn("MediaStore.Audio.Media.GENRE", storage_kt)
        self.assertIn("ClipData.newRawUri", storage_kt)
        self.assertIn("fun saveImageDataUrlToDownloads", storage_kt)

        with open(os.path.join(java_dir, "MainActivity.kt"), encoding="utf-8") as kf:
            main_kt = kf.read()
        self.assertIn("fun saveImageDataUrl", main_kt)
        self.assertIn("fun syncSystemBarTheme", main_kt)

        with open(os.path.join(java_dir, "MediaPlaybackService.kt"), encoding="utf-8") as mf:
            media_kt = mf.read()
        self.assertIn('PlaybackCommandBus.dispatch("play")', media_kt)

        # Mobile v1.8.4 Decluttered Lyrics Stage & Tune Drawer checks
        for lyr_tok in (
            'id="lyrTuneToggleBtn"',
            'id="lyrTuneDrawer"',
            'id="lyrResumeSyncBtn"',
            'aria-controls="lyrTuneDrawer"',
            'role="toolbar"',
        ):
            self.assertIn(lyr_tok, mob_html, f"Expected Mobile Lyrics UI declutter token missing: {lyr_tok}")

    def test_v184_android_audit_regressions(self):
        """Regression tests for v1.8.4 Android audit fixes across Python, Kotlin, and mobile_gui."""
        import android_api as android_api_mod

        tmp = tempfile.mkdtemp(prefix="bv_and_v184_reg_")
        try:
            app_files_dir = os.path.join(tmp, "files")
            music_dir = os.path.join(tmp, "music")
            os.makedirs(app_files_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_files_dir, default_music_dir=music_dir)
            api.save_settings({"export_public_music": True, "custom_tree_uri": "content://tree/test"})

            cached_mp3 = os.path.join(tmp, "cached_song.mp3")
            with open(cached_mp3, "wb") as f:
                f.write((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 4)

            with patch.object(api, "materialize_saf_uri", return_value=cached_mp3), \
                 patch.object(android_api_mod.ffmpeg_bridge, "resolve_content_uri_meta", return_value={"name": "Song.mp3"}), \
                 patch.object(android_api_mod.ffmpeg_bridge, "export_to_mediastore", return_value=""):
                res = api.save_lyrics_offset(
                    file_path="content://com.android.externalstorage.documents/tree/test/document/Song.mp3",
                    offset_sec=0.5,
                    synced_text="[00:05.00]Line",
                )
            self.assertFalse(res.get("success"))
            self.assertIn("Failed to export calibrated audio", res.get("error", ""))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "StorageHelper.kt"), encoding="utf-8") as sf:
            storage_kt = sf.read()
        saf_copy_idx = storage_kt.index("inStream.copyTo(outStream)")
        saf_del_idx = storage_kt.index("DocumentsContract.deleteDocument(resolver, existingUri)")
        self.assertLess(saf_copy_idx, saf_del_idx)
        ms_pending_zero_idx = storage_kt.index("put(MediaStore.Audio.Media.IS_PENDING, 0)")
        ms_old_del_idx = storage_kt.index("oldId != newRowId")
        self.assertLess(ms_pending_zero_idx, ms_old_del_idx)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        self.assertIn("if (dialogs[i] === 'nowPlayingDialog' && App.player.queueOpen)", mob_html)
        self.assertIn("if (!needsFill && App.player.repeat === 'off' && q.length <= 2) needsFill = true;", mob_html)
        self.assertIn('id="eqPreampSlider" min="-12" max="6" step="0.1"', mob_html)
        self.assertIn("App.eq.preampNode", mob_html)
        self.assertIn("App.eq.abBypassed", mob_html)
        self.assertIn("grid-template-rows: 0fr;", mob_html)
        self.assertIn(".lyr-tune-drawer.is-open", mob_html)
        self.assertIn("setMobileTuneDrawerOpen", mob_html)
        self.assertIn("drawer.inert = !nextOpen;", mob_html)

    def test_v184_mobile_spotify_home_shortcuts_filters_and_vault_queue(self):
        """Verify Mobile v1.8.4 Spotify-inspired Home filters, 2x3 shortcuts, airy shelves, direct playlist/chart play, and full Vault queue."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            'id="homeFilterChips"',
            'id="homeShortcutsGrid"',
            'id="homePlayTrendingBtn"',
            'id="homeShuffleVaultBtn"',
            ".home-filter-bar",
            ".home-shortcut-grid",
            ".home-shelf",
            ".home-tile-play-fab",
            "overscroll-behavior-x: contain;",
            "setMobileHomeFilter(",
            "renderHomeShortcuts()",
            "getMobileFavoritesPool()",
            "playHomeFavorites()",
            "shuffleHomeVault()",
            "_applyMobileHomeAccent()",
            "playTrackList(App.libraryTracks.slice(), i, { context: 'library' })",
        ):
            self.assertIn(tok, mob_html, f"Expected Mobile Home Spotify-upgrade token missing: {tok}")
        self.assertNotIn("playTrackList(vaultSlice, i);", mob_html)

    def test_v185_phase1_daily_mixes_bridge_avoid_artists_and_mobile_ui(self):
        """Verify Phase 1 Android /api/get_daily_mixes bridge, MainActivity routing, version 1.8.5/192, and Mobile UI tokens."""
        from unittest.mock import MagicMock, patch

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v185_p1_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            def fake_get(url, params=None, timeout=10):
                resp = MagicMock(status_code=200)
                term = str((params or {}).get("term", "")).lower()
                if "pritam" in term or "bollywood" in term or "hindi" in term:
                    results = [
                        {"trackId": 911, "trackName": "Kesariya", "artistName": "Pritam & Arijit Singh", "primaryGenreName": "Bollywood", "trackTimeMillis": 268000, "artworkUrl100": "https://ex/k.jpg"},
                        {"trackId": 913, "trackName": "Shayad", "artistName": "Pritam", "primaryGenreName": "Bollywood", "trackTimeMillis": 248000, "artworkUrl100": "https://ex/sh.jpg"},
                        {"trackId": 912, "trackName": "Skip Me", "artistName": "Muted Singer", "primaryGenreName": "Bollywood", "trackTimeMillis": 190000, "artworkUrl100": "https://ex/s.jpg"},
                    ]
                elif "weeknd" in term or "pop" in term:
                    results = [
                        {"trackId": 921, "trackName": "Blinding Lights", "artistName": "The Weeknd", "primaryGenreName": "Pop", "trackTimeMillis": 200000, "artworkUrl100": "https://ex/b.jpg"},
                        {"trackId": 922, "trackName": "Save Your Tears", "artistName": "The Weeknd", "primaryGenreName": "Pop", "trackTimeMillis": 215000, "artworkUrl100": "https://ex/st.jpg"},
                    ]
                else:
                    results = [
                        {"trackId": 931, "trackName": "Excuses", "artistName": "AP Dhillon", "primaryGenreName": "Punjabi Pop", "trackTimeMillis": 176000, "artworkUrl100": "https://ex/ex.jpg"},
                        {"trackId": 932, "trackName": "Softly", "artistName": "Karan Aujla", "primaryGenreName": "Punjabi Pop", "trackTimeMillis": 155000, "artworkUrl100": "https://ex/so.jpg"},
                    ]
                resp.json.return_value = {"results": results}
                return resp

            with patch("discover_service.requests.get", side_effect=fake_get):
                st, res = router.dispatch_api(
                    "POST",
                    "/api/get_daily_mixes",
                    json.dumps({
                        "artist_profiles": [
                            {"artist": "Pritam", "genre": "Bollywood", "score": 10},
                            {"artist": "The Weeknd", "genre": "Pop", "score": 8},
                        ],
                        "avoid_artists": ["Muted Singer"],
                        "limit_per_mix": 8,
                        "region": "in",
                    }),
                )
            self.assertEqual(st, 200)
            self.assertTrue(res.get("success"), res)
            self.assertGreaterEqual(len(res.get("mixes") or []), 2)
            for mix in res.get("mixes") or []:
                for tr in mix.get("tracks") or []:
                    self.assertNotIn("muted singer", tr.get("artist", "").lower())
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('cleanRoute == "/api/get_daily_mixes"', kt_src)

        with open(os.path.join(ANDROID_DIR, "app", "build.gradle.kts"), encoding="utf-8") as gf:
            gradle_src = gf.read()
        self.assertIn("versionCode = 192", gradle_src)
        self.assertIn('versionName = "1.8.5"', gradle_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for tok in (
            'id="homeDailyMixesSection"',
            'id="homeRepeatSection"',
            'id="autoMixDialog"',
            'id="tmHideTrackBtn"',
            'id="tmMuteArtistBtn"',
            ".mob-dm-card",
            "loadMobileTasteEngine()",
            "getMobileOnRepeatTracks(",
            "getMobileRepeatRewindTracks(",
            "saveMobileRepeatAsPlaylist",
            "v1.8.5",
        ):
            self.assertIn(tok, mob_html, f"Expected Phase 1 Mobile token missing: {tok}")

    def test_v185_phase2_fresh_radar_mood_bridge_canvas_smart_vault_and_pins(self):
        """Verify Phase 2 Android /api/get_fresh_radar and /api/get_mood_mix routes, Kotlin routing, and Mobile UI."""
        from unittest.mock import MagicMock, patch

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v185_p2_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            def fake_get(url, params=None, timeout=10):
                resp = MagicMock(status_code=200)
                term = str((params or {}).get("term", "")).lower()
                if "focus" in term or "lofi" in term or "calm" in term:
                    results = [
                        {"trackId": 501, "trackName": "Deep Focus Tape", "artistName": "Nujabes", "primaryGenreName": "Instrumental", "trackTimeMillis": 210000, "artworkUrl100": "https://ex/f501.jpg"},
                        {"trackId": 502, "trackName": "Muted Focus", "artistName": "Muted Artist", "primaryGenreName": "Instrumental", "trackTimeMillis": 180000, "artworkUrl100": "https://ex/f502.jpg"},
                    ]
                else:
                    results = [
                        {"trackId": 601, "trackName": "Owned Song", "artistName": "AP Dhillon", "primaryGenreName": "Punjabi Pop", "trackTimeMillis": 190000, "artworkUrl100": "https://ex/o601.jpg"},
                        {"trackId": 602, "trackName": "New Punjabi Single", "artistName": "AP Dhillon", "primaryGenreName": "Punjabi Pop", "trackTimeMillis": 175000, "artworkUrl100": "https://ex/n602.jpg", "releaseDate": "2026-03-01"},
                    ]
                resp.json.return_value = {"results": results}
                return resp

            with patch("discover_service.requests.get", side_effect=fake_get):
                st_fr, res_fr = router.dispatch_api(
                    "POST",
                    "/api/get_fresh_radar",
                    json.dumps({
                        "seed_artists": ["AP Dhillon"],
                        "vault_keys": ["owned song|ap dhillon"],
                        "avoid_artists": ["Muted Artist"],
                        "limit": 8,
                        "region": "in",
                    }),
                )
                self.assertEqual(st_fr, 200)
                self.assertTrue(res_fr.get("success"), res_fr)
                fr_titles = [t.get("title") for t in (res_fr.get("fresh_tracks") or [])]
                self.assertIn("New Punjabi Single", fr_titles)
                self.assertNotIn("Owned Song", fr_titles)

                st_md, res_md = router.dispatch_api(
                    "POST",
                    "/api/get_mood_mix",
                    json.dumps({
                        "mood_key": "focus",
                        "avoid_artists": ["Muted Artist"],
                        "limit": 8,
                        "region": "in",
                    }),
                )
                self.assertEqual(st_md, 200)
                self.assertTrue(res_md.get("success"), res_md)
                self.assertEqual(res_md.get("mood_key"), "focus")
                for mt in res_md.get("tracks") or []:
                    self.assertNotIn("muted artist", mt.get("artist", "").lower())
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('cleanRoute == "/api/get_fresh_radar"', kt_src)
        self.assertIn('cleanRoute == "/api/get_mood_mix"', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for tok in (
            'id="homeMoodSection"',
            'id="homeFreshRadarSection"',
            'id="homeBecauseSection"',
            'id="homeSmartVaultSection"',
            'id="plPinHomeBtn"',
            'id="mobMixDlgPinBtn"',
            "BeatVaultMixArt",
            "toggleMobilePin(",
            "getMobileSmartVaultTracks(",
            "loadMobileFreshRadar(",
            "loadMobileMoodMix(",
        ):
            self.assertIn(tok, mob_html, f"Expected Phase 2 Mobile token missing: {tok}")

    def test_v185_phase3_artist_hub_bridge_preview_and_mobile_smart_shuffle(self):
        """Verify Phase 3 Android: /api/get_artist_hub bridge, isSlowBg, safe 30s preview, Artist Hub & Smart Shuffle."""
        from unittest.mock import MagicMock, patch

        tmp_dir = tempfile.mkdtemp(prefix="bv_v185_p3_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            def fake_get(url, params=None, timeout=10):
                resp = MagicMock(status_code=200)
                entity = str((params or {}).get("entity", "")).lower()
                if entity == "album":
                    results = [
                        {
                            "collectionId": 41,
                            "collectionName": "Shreya Unplugged",
                            "artistName": "Shreya Ghoshal",
                            "primaryGenreName": "Bollywood",
                            "artworkUrl100": "https://ex/sg_alb.jpg",
                            "releaseDate": "2024-09-01",
                            "trackCount": 8,
                        }
                    ]
                else:
                    results = [
                        {
                            "trackId": 51,
                            "trackName": "Deewani Mastani",
                            "artistName": "Shreya Ghoshal",
                            "collectionName": "Bajirao Mastani",
                            "primaryGenreName": "Bollywood",
                            "trackTimeMillis": 340000,
                            "artworkUrl100": "https://ex/dm.jpg",
                            "previewUrl": "https://ex/dm_prev.m4a",
                        },
                        {
                            "trackId": 52,
                            "trackName": "Muted Feature",
                            "artistName": "Shreya Ghoshal & Muted Artist",
                            "collectionName": "Mix",
                            "primaryGenreName": "Bollywood",
                            "trackTimeMillis": 210000,
                            "artworkUrl100": "https://ex/mf.jpg",
                        },
                    ]
                resp.json.return_value = {"results": results}
                return resp

            with patch("discover_service.requests.get", side_effect=fake_get):
                st_bad, res_bad = router.dispatch_api(
                    "POST",
                    "/api/get_artist_hub",
                    json.dumps({"artist_name": "Unknown Artist", "region": "in"}),
                )
                self.assertEqual(st_bad, 200)
                self.assertFalse(res_bad.get("success"))

                st_ok, res_ok = router.dispatch_api(
                    "POST",
                    "/api/get_artist_hub",
                    json.dumps({"artist_name": "Shreya Ghoshal", "region": "in", "avoid_artists": ["Muted Artist"], "limit": 12}),
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(res_ok.get("success"), res_ok)
                self.assertEqual(res_ok.get("artist"), "Shreya Ghoshal")
                self.assertIn("Deewani Mastani", [t.get("title") for t in (res_ok.get("top_tracks") or [])])
                self.assertIn("Shreya Unplugged", [a.get("title") for a in (res_ok.get("albums") or [])])
                sim_names = [s.get("name") for s in (res_ok.get("similar_artists") or [])]
                self.assertNotIn("Muted Artist", sim_names)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('cleanRoute == "/api/get_artist_hub"', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for tok in (
            'id="bvMobilePreviewAudio"',
            'id="bvMobilePreviewPill"',
            'id="artistHubDialog"',
            'id="plSmartShuffleBtn"',
            'id="tmPreviewBtn"',
            'id="tmArtistHubBtn"',
            "openMobileArtistHub(",
            "startMobilePreview(",
            "smartShuffleActivePlaylist(",
            "quickAddMobileSmartInject(",
            "'artistHubDialog'",
        ):
            self.assertIn(tok, mob_html, f"Expected Phase 3 Mobile token missing: {tok}")

    def test_v185_phase4_lyrics_search_bridge_kotlin_and_mobile_ui(self):
        """Verify Phase 4 Android: /api/search_lyrics bridge, MainActivity isSlowBg, Vault+LRCLIB & Mobile UI."""
        from unittest.mock import MagicMock, patch

        tmp_dir = tempfile.mkdtemp(prefix="bv_v185_p4_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            mp3_path = os.path.join(music_dir, "Night_Vibe.mp3")
            lrc_path = os.path.join(music_dir, "Night_Vibe.lrc")
            with open(mp3_path, "wb") as f:
                f.write(b"ID3" + b"\x00" * 64)
            with open(lrc_path, "w", encoding="utf-8") as f:
                f.write("[00:18.00]Walking down the neon avenue tonight\n")

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            def fake_lrclib(url, params=None, headers=None, timeout=8):
                resp = MagicMock(status_code=200)
                resp.json.return_value = [
                    {
                        "id": 771,
                        "trackName": "Neon Midnight",
                        "artistName": "Synth Wave",
                        "albumName": "Drive",
                        "duration": 215,
                        "syncedLyrics": "[00:44.00]Neon avenue lights never fade away\n",
                        "plainLyrics": "Neon avenue lights never fade away",
                    }
                ]
                return resp

            with patch("lyrics_service.requests.get", side_effect=fake_lrclib):
                st, res = router.dispatch_api(
                    "POST",
                    "/api/search_lyrics",
                    json.dumps({
                        "query": "neon avenue",
                        "limit": 10,
                        "local_tracks": [
                            {
                                "id": "mob_loc_1",
                                "title": "Night Vibe",
                                "artist": "Local Singer",
                                "album": "Saved",
                                "duration": "3:10",
                                "duration_sec": 190,
                                "file_path": mp3_path,
                            }
                        ],
                    }),
                )
            self.assertEqual(st, 200)
            self.assertTrue(res.get("success"), res)
            self.assertEqual(res.get("local_count"), 1)
            self.assertEqual(res.get("online_count"), 1)
            trks = res.get("tracks") or []
            self.assertEqual(trks[0].get("match_source"), "Vault Lyrics")
            self.assertEqual(trks[1].get("match_source"), "Online Lyrics")
            self.assertIn("neon avenue", trks[1].get("matched_line", "").lower())
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('cleanRoute == "/api/search_lyrics"', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for tok in (
            'id="discModeSongsBtn"',
            'id="discModeLyricsBtn"',
            "/api/search_lyrics",
            "setMobileDiscoverSearchMode(",
            "matched_line",
            "Search by Lyrics:",
        ):
            self.assertIn(tok, mob_html, f"Expected Phase 4 Mobile token missing: {tok}")

    def test_v185_mobile_daily_mix_spotify_view_inspector_handoff_and_menus(self):
        """Verify Mobile Spotify-style Daily Mix screen, Playlists Daily Mix cards, Ingest Inspector handoff, and menus in v1.8.5."""
        with open(os.path.join(ANDROID_DIR, "app", "build.gradle.kts"), encoding="utf-8") as gf:
            gradle_src = gf.read()
        self.assertIn("versionCode = 192", gradle_src)
        self.assertIn('versionName = "1.8.5"', gradle_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            'id="view-mix"',
            'id="libraryDailyMixPane"',
            'id="libraryDailyMixGrid"',
            'id="mixViewBackBtn"',
            'id="mixViewMenuBtn"',
            'id="mobMixOverflowMenu"',
            'id="mixPlayAllBtn"',
            'id="mixShuffleBtn"',
            'id="mixSavePlBtn"',
            'id="mixDownloadBtn"',
            'id="mixPinBtn"',
            'id="mixSmartShuffleBtn"',
            'id="mixTrackList"',
            'id="tmInspectBtn"',
            'id="tmAlbumBtn"',
            "openMobileMixView(",
            "openMobileMixInInspector(",
            "sendMobileTrackToInspector(",
            "goBackFromMobileMix",
            "toggleMobileMixMenu",
            "runMobileMixMenuAction",
            "openTrackMenu(tr, { fromMix: true })",
            ".mob-mix-hero",
            ".mob-mix-menu",
        ):
            self.assertIn(tok, mob_html, f"Expected Mobile Mix View token missing: {tok}")

    def test_v185_mobile_clean_top_and_bottom_navbar(self):
        """Verify Mobile decluttered Top Navbar + 4-tab Spotify-style Bottom Navbar + Downloads sub-switcher in v1.8.5."""
        with open(os.path.join(ANDROID_DIR, "app", "build.gradle.kts"), encoding="utf-8") as gf:
            gradle_src = gf.read()
        self.assertIn("versionCode = 192", gradle_src)
        self.assertIn('versionName = "1.8.5"', gradle_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            'class="brand-logo-wrap"',
            'class="status-dot brand-live-dot"',
            'class="header-status-pill is-idle"',
            ".header-status-pill.is-idle",
            "grid-template-columns: repeat(4, 1fr);",
            ".nav-icon-pill",
            'id="ingestModeQueueBtn"',
            'id="queueModeLinkBtn"',
            'id="ingestQueueCountTag"',
            "((viewName === 'queue' || viewName === 'inspector')",
            'id="headerInsightsBtn"',
        ):
            self.assertIn(tok, mob_html, f"Expected clean navbar token missing: {tok}")

        header_start = mob_html.index('<header class="app-header">')
        header_end = mob_html.index('</header>', header_start)
        header_block = mob_html[header_start:header_end]
        self.assertNotIn('id="headerInsightsBtn"', header_block)

        nav_start = mob_html.index('<nav class="bottom-nav"')
        nav_end = mob_html.index('</nav>', nav_start)
        nav_block = mob_html[nav_start:nav_end]
        self.assertEqual(nav_block.count('class="nav-btn"'), 4)
        self.assertNotIn('data-nav="queue"', nav_block)

    def test_v185_android_45_to_60_mix_algorithm_and_limits(self):
        """Verify Android 45-60 song auto-playlist sizing across discover_service, bridges, and mobile_gui."""
        from unittest.mock import MagicMock, patch

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            "limit_per_mix: 50",
            "limit: 50",
            "limit: 48",
            "limit: 45",
            "App.moodMix.tracks = merged.slice(0, 55);",
            "var max = limit || 50;",
            "getMobileOnRepeatTracks(50)",
        ):
            self.assertIn(tok, mob_html, f"Expected Mobile 45-60 mix token missing: {tok}")

        tmp_dir = tempfile.mkdtemp(prefix="bv_android_v185_4560_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            artists_bank = [
                "Pritam", "Arijit Singh", "Shreya Ghoshal", "Atif Aslam", "Jubin Nautiyal",
                "Armaan Malik", "Darshan Raval", "Mithoon", "Papon", "Mohit Chauhan",
                "Karan Aujla", "Diljit Dosanjh", "AP Dhillon", "Anuv Jain", "The Weeknd",
                "Dua Lipa", "Ed Sheeran", "Bruno Mars", "Billie Eilish", "Coldplay",
            ]
            large_pool = [
                {
                    "trackId": 40000 + i,
                    "trackName": f"Mix Anthem #{i + 1}",
                    "artistName": artists_bank[i % len(artists_bank)],
                    "primaryGenreName": "Bollywood" if i % 2 == 0 else "Pop",
                    "trackTimeMillis": 210000 + (i % 4) * 7000,
                    "artworkUrl100": f"https://ex/m_{i}.jpg",
                    "releaseDate": "2025-11-01",
                }
                for i in range(60)
            ]

            def fake_get(url, params=None, timeout=10):
                resp = MagicMock(status_code=200)
                term = str((params or {}).get("term", "")).lower()
                # Prefix titles slightly per term so Mix 1/2/3 get distinct pools without exhausting cross-mix dedup
                prefix = "M1" if "bollywood" in term or "hindi" in term or "arijit" in term or "pritam" in term else ("M2" if "punjabi" in term or "diljit" in term or "aujla" in term else "M3")
                items = [dict(x, trackName=f"{prefix} {x['trackName']}") for x in large_pool]
                resp.json.return_value = {"results": items}
                return resp

            with patch("discover_service.requests.get", side_effect=fake_get):
                st, res = router.dispatch_api(
                    "POST",
                    "/api/get_daily_mixes",
                    json.dumps({
                        "artist_profiles": [
                            {"artist": "Pritam", "genre": "Bollywood", "score": 11},
                            {"artist": "Karan Aujla", "genre": "Punjabi Pop", "score": 9},
                            {"artist": "The Weeknd", "genre": "Pop", "score": 8},
                        ],
                        "limit_per_mix": 50,
                        "region": "in",
                    }),
                )
            self.assertEqual(st, 200)
            self.assertTrue(res.get("success"), res)
            mixes = res.get("mixes") or []
            self.assertEqual(len(mixes), 3)
            self.assertGreaterEqual(len(mixes[0].get("tracks") or []), 45)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_v185_mobile_wrapped_insights_tab_story_deck_and_replay_mix(self):
        """Verify Mobile dedicated #view-insights Wrapped tab, Audio Aura, Story Deck, back nav & 4-tab bar preservation."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            '<section id="view-insights"',
            'id="insViewBackBtn"',
            'id="mobBtnPlayStory"',
            'id="insightsViewTablist"',
            'id="insightsViewBody"',
            'id="mobWrappedStoryDialog"',
            'id="mobStoryAudio"',
            "insights: 'Wrapped | BeatVault Android'",
            "function goBackFromInsights()",
            "function openMobileTopSongsMixView()",
            "async function saveMobileTopSongsPlaylist()",
            "function openMobileWrappedStory(startIdx)",
            "function closeMobileWrappedStory()",
            "topTracksFull",
            "The Nocturnal Explorer",
            "The Replay Architect",
        ):
            self.assertIn(token, mob_html, f"Expected Mobile Wrapped Hub token missing: {token}")

        # Ensure Mobile's 4-tab bottom navbar stayed clean without extra crowded buttons
        nav_start = mob_html.index('<nav class="bottom-nav"')
        nav_end = mob_html.index("</nav>", nav_start)
        nav_block = mob_html[nav_start:nav_end]
        self.assertEqual(nav_block.count('class="nav-btn"'), 4)
        self.assertNotIn('data-nav="insights"', nav_block)

    def test_v185_mobile_insights_v2_algorithm_parity_and_year_metadata(self):
        """Verify Mobile Insights v2 parity (3-mode rank, Shannon diversity, phases, per-period skips) and release year scan extraction."""
        import json
        import subprocess
        from unittest.mock import MagicMock, patch
        from mutagen.id3 import ID3, TIT2, TPE1, TALB, TDRC
        from discover_service import DiscoverService

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for token in (
            "insightsRankToolbar",
            "rankBar.setAttribute('role', 'toolbar')",
            "rankBar.setAttribute('focusgroup', 'toolbar wrap')",
            ".mob-ins-rank-bar",
            ".mob-ins-dna-grid",
            ".mob-ins-heat-grid",
            ".mob-ins-phase-grid",
            "insightsSkipEvents",
            "computeMobileShannonPct",
            "computeMobileMilestonesAndSessions",
            "computeMobileEvolutionPhases",
            "Obsessed S-Tier",
            "The Album Immersionist",
            "function setMobileInsightsRankBy(",
            "setRankBy: setMobileInsightsRankBy",
        ):
            self.assertTrue(token in mob_html, f"Expected Mobile Insights v2 token missing: {token}")

        # 1. Android DiscoverService RSS hydration copies releaseDate -> release_date
        ds = DiscoverService()
        rss_tracks = [{"title": "Mobile Track", "artist": "Artist M", "id": "discover_456"}]
        with patch.object(
            ds,
            "_http_get",
            return_value=MagicMock(
                status_code=200,
                json=lambda: {
                    "results": [
                        {
                            "trackId": 456,
                            "trackTimeMillis": 198000,
                            "releaseDate": "2018-09-21T07:00:00Z",
                        }
                    ]
                },
            ),
        ):
            ds._hydrate_rss_durations(rss_tracks, "in")
        self.assertEqual(rss_tracks[0].get("release_date"), "2018-09-21")

        # 2. AndroidAppAPI._inspect_local_audio_metadata extracts ID3 TDRC release year
        tmp_dir = tempfile.mkdtemp(prefix="bv_and_year_")
        try:
            app_dir = os.path.join(tmp_dir, "files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            mp3_path = os.path.join(music_dir, "Mobile Year Test.mp3")
            with open(mp3_path, "wb") as f:
                f.write(make_minimal_mp3_bytes())
            tags = ID3()
            tags.add(TIT2(encoding=3, text="Mobile Year Test"))
            tags.add(TPE1(encoding=3, text="Artist Mobile"))
            tags.add(TALB(encoding=3, text="After Hours"))
            tags.add(TDRC(encoding=3, text="2020-03-20"))
            tags.save(mp3_path, v2_version=3)
            meta = api._inspect_local_audio_metadata(mp3_path, "Mobile Year Test.mp3")
            self.assertEqual(meta.get("year"), 2020)
            self.assertEqual(meta.get("album"), "After Hours")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # 3. Live Node execution against Mobile Insights v2 functions
        node_bin = shutil.which("node")
        if node_bin:
            start_idx = mob_html.index("var MOBILE_INSIGHTS_MAX = 2500;")
            end_idx = mob_html.index("function resolveMobilePlayTargetFromWrappedTrack(tr)")
            mob_engine_src = mob_html[start_idx:end_idx]
            js_test = f"""
const store = {{}};
global.localStorage = {{
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => {{ store[k] = String(v); }},
  removeItem: (k) => {{ delete store[k]; }}
}};
global.document = {{ activeElement: null, createElement: () => ({{}}) }};
function el() {{ return null; }}
function showToast() {{}}
function renderHome() {{}}
function renderInsightsDialog() {{}}
function recordMobileTasteSignal() {{}}
function getMobileArtistSignalAdj() {{ return 0; }}
function getMobileTrackSignalStats() {{ return {{ skips: 0, completions: 1 }}; }}
function isTrackFavorite(t) {{ return t && /starlight/i.test(String(t.title || '')); }}
const App = {{
  view: 'insights',
  insightsPeriod: 'all',
  insightsRankBy: 'affinity',
  insightsEvents: [],
  insightsSkipEvents: [],
  insightsArchive: null,
  insightsSkipped: 0,
  libraryTracks: [
    {{ title: 'Starlight', artist: 'Muse', album: 'Black Holes', genre: 'rock', year: 2006, format: 'flac', file_path: '/m/star.flac' }},
    {{ title: 'Short Skip Bait', artist: 'Other', album: 'Unknown Album', genre: 'hip hop', year: 2023, format: 'mp3' }}
  ],
  playlists: []
}};
{mob_engine_src}
loadMobileInsightsStore();
const now = Date.now();
const day = 86400000;
App.insightsEvents = [
  {{ ts: now - 5*day, hour: 23, sec: 240, completed: true, title: 'Starlight', artist: 'Muse', album: 'Black Holes', genre: 'rock', year: 2006, duration_sec: 240, isFlac: true, isVault: true }},
  {{ ts: now - 5*day + 280000, hour: 23, sec: 230, completed: true, title: 'Starlight', artist: 'Muse', album: 'Black Holes', genre: 'rock', year: 2006, duration_sec: 240, isFlac: true, isVault: true }},
  {{ ts: now - 1*day, hour: 14, sec: 33, completed: false, title: 'Short Skip Bait', artist: 'Other', album: 'Unknown Album', genre: 'hip hop', year: 2023, duration_sec: 220 }},
  {{ ts: now - 1*day + 100000, hour: 14, sec: 34, completed: false, title: 'Short Skip Bait', artist: 'Other', album: 'Unknown Album', genre: 'hip hop', year: 2023, duration_sec: 220 }},
  {{ ts: now - 1*day + 200000, hour: 14, sec: 32, completed: false, title: 'Short Skip Bait', artist: 'Other', album: 'Unknown Album', genre: 'hip hop', year: 2023, duration_sec: 220 }}
];
App.insightsSkipEvents = [
  {{ ts: now - 4*day, title: 'Old', artist: 'Other' }},
  {{ ts: now - 500, title: 'Fresh', artist: 'Other' }}
];
const preSkip = App.insightsSkipEvents.length;
recordMobilePlayProgress({{ title: 'Tiny Skit', artist: 'Muse', duration_sec: 14 }}, 4.5, 14, 101);
recordMobilePlayProgress({{ title: 'Tiny Skit', artist: 'Muse', duration_sec: 14 }}, 4.5, 14, 101);
flushMobileInsightsSession('skip');
const midSkip = App.insightsSkipEvents.length;
recordMobilePlayProgress({{ title: 'True Skip', artist: 'Other', duration_sec: 200 }}, 3, 200, 102);
flushMobileInsightsSession('skip');
const postSkip = App.insightsSkipEvents.length;

App.insightsRankBy = 'affinity';
const sAff = getMobileInsightsStats('all');
App.insightsRankBy = 'plays';
const sPl = getMobileInsightsStats('all');
const sTod = getMobileInsightsStats('today');
console.log(JSON.stringify({{
  preSkip, midSkip, postSkip,
  affTop: sAff.topTracks[0] && sAff.topTracks[0].title,
  plTop: sPl.topTracks[0] && sPl.topTracks[0].title,
  albums: sAff.topAlbums.map(a => a.name),
  genres: sAff.topGenres.map(g => g.name),
  decades: sAff.topDecades.map(d => d.decade),
  dnaCount: sAff.sonicDna.length,
  phases: sAff.evolutionPhases.length,
  allSkips: sAff.skips,
  todaySkips: sTod.skips
}}));
"""
            with tempfile.TemporaryDirectory(prefix="bv_node_mob_") as js_tmp:
                js_path = os.path.join(js_tmp, "mob_insights_v2.js")
                with open(js_path, "w", encoding="utf-8") as jf:
                    jf.write(js_test)
                res = subprocess.run([node_bin, js_path], capture_output=True, text=True, check=False, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["preSkip"], out["midSkip"])
            self.assertEqual(out["preSkip"] + 1, out["postSkip"])
            self.assertEqual(out["affTop"], "Starlight")
            self.assertEqual(out["plTop"], "Short Skip Bait")
            self.assertEqual(out["albums"], ["Black Holes"])
            self.assertIn("Hip-Hop/Rap", out["genres"])
            self.assertIn("2000s", out["decades"])
            self.assertEqual(out["dnaCount"], 5)
            self.assertGreaterEqual(out["phases"], 2)
            self.assertGreater(out["allSkips"], out["todaySkips"])

    def test_v185_mobile_playlist_creation_v2_smart_builder_enhance_and_flow(self):
        """Verify Mobile Playlist Creation v2 (bridge routing, MainActivity.kt allowlist, Smart Builder, Enhance, Mix Mode, and Smart Flow)."""
        import json
        import re
        import shutil
        import subprocess
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('cleanRoute == "/api/generate_smart_playlist"', kt_src)
        self.assertIn('cleanRoute == "/api/suggest_playlist_additions"', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        self.assertNotIn('id="homeMobMixModeToolbar"', mob_html)
        self.assertNotIn('id="mixMobModeToolbar"', mob_html)
        for tok in (
            'id="pfAiBuilderBox"',
            'id="pfSmartPromptInput"',
            'data-mob-pl-vibe="workout"',
            'data-mob-pl-blend="discover"',
            'data-mob-pl-count="50"',
            'id="plApplyFlowBtn"',
            'id="plEnhanceCard"',
            '<option value="flow">',
            "initMobileToolbarFocusgroups",
            "computeMobileCentroid",
            "optimizeMobileFlowTracks",
            "/api/suggest_playlist_additions",
            "/api/generate_smart_playlist",
        ):
            self.assertIn(tok, mob_html, f"Expected Mobile Playlist v2 token missing: {tok}")

        tmp_dir = tempfile.mkdtemp(prefix="bv_and_plv2_")
        try:
            app_dir = os.path.join(tmp_dir, "files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            catalog = [
                {"trackId": 301, "trackName": "Late Night Lofi", "artistName": "Kaito", "trackTimeMillis": 180000, "primaryGenreName": "Chill"},
                {"trackId": 302, "trackName": "Moonlit Synth", "artistName": "Nora", "trackTimeMillis": 195000, "primaryGenreName": "Electronic"},
                {"trackId": 303, "trackName": "Velvet Rain", "artistName": "Sora", "trackTimeMillis": 205000, "primaryGenreName": "R&B"},
                {"trackId": 304, "trackName": "After Hours Drive", "artistName": "Milo", "trackTimeMillis": 212000, "primaryGenreName": "Chill"},
                {"trackId": 305, "trackName": "Amber Glow", "artistName": "Aya", "trackTimeMillis": 188000, "primaryGenreName": "Acoustic"},
                {"trackId": 306, "trackName": "Night Train Home", "artistName": "Riku", "trackTimeMillis": 201000, "primaryGenreName": "Indie"},
                {"trackId": 307, "trackName": "Soft Horizon", "artistName": "Kaito", "trackTimeMillis": 175000, "primaryGenreName": "Chill"},
            ]

            def fake_resp(url, params=None, headers=None, timeout=8):
                r = MagicMock(status_code=200)
                r.json.return_value = {"results": catalog}
                return r

            local_pool = [
                {"id": "lv1", "title": "Channa Mereya", "artist": "Arijit Singh", "genre": "Romance", "file_path": "/m/cm.mp3"},
                {"id": "lv2", "title": "Late Night Lofi", "artist": "Kaito", "genre": "Chill", "file_path": "/m/lnl.mp3"},
            ]

            with patch("discover_service.requests.get", side_effect=fake_resp):
                st_gen, res_gen = router.dispatch_api(
                    "POST",
                    "/api/generate_smart_playlist",
                    json.dumps({
                        "prompt": "chill night drive",
                        "vibe_key": "chill",
                        "mix_mode": "balanced",
                        "limit": 10,
                        "region": "in",
                        "seed_artists": ["Kaito", "Nora"],
                        "seed_genres": ["Chill"],
                        "artist_profiles": [{"artist": "Kaito", "genre": "Chill", "score": 6.0}],
                        "local_tracks": local_pool,
                    }),
                )
                self.assertEqual(st_gen, 200)
                self.assertTrue(res_gen.get("success"), res_gen)
                self.assertGreaterEqual(len(res_gen.get("tracks") or []), 5)
                gen_arts = [t["artist"] for t in res_gen["tracks"]]
                for ia in range(1, len(gen_arts)):
                    self.assertNotEqual(gen_arts[ia], gen_arts[ia - 1], f"Adjacent repeat in Android mix: {gen_arts}")

                st_enh, res_enh = router.dispatch_api(
                    "POST",
                    "/api/suggest_playlist_additions",
                    json.dumps({
                        "playlist_tracks": [
                            {"title": "Late Night Lofi (Slowed & Reverb)", "artist": "Kaito", "genre": "Chill"},
                            {"title": "Moonlit Synth", "artist": "Nora", "genre": "Electronic"},
                        ],
                        "playlist_name": "Night Chill",
                        "limit": 8,
                        "region": "in",
                        "local_tracks": local_pool + [{"id": "lv3", "title": "Starry Breeze", "artist": "Kaito", "genre": "Chill", "file_path": "/m/sb.mp3"}],
                    }),
                )
                self.assertEqual(st_enh, 200)
                self.assertTrue(res_enh.get("success"), res_enh)
                enh_titles = [t["title"] for t in res_enh.get("tracks") or []]
                self.assertNotIn("Late Night Lofi", enh_titles)
                self.assertNotIn("Moonlit Synth", enh_titles)
                self.assertIn("Starry Breeze", enh_titles)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        node_bin = shutil.which("node")
        if node_bin:
            mob_match = re.search(
                r"(function estimateMobileTrackProfile\(track\).*?function optimizeMobileFlowTracks\(tracks\)\s*\{.*?\n\s*\})",
                mob_html,
                re.DOTALL,
            )
            self.assertIsNotNone(mob_match, "Expected Mobile playlist flow functions")
            js_mob = mob_match.group(1) + """
const sample = [
  { title: 'T1', artist: 'ArtA', genre: 'Workout' },
  { title: 'T2', artist: 'ArtA', genre: 'Workout' },
  { title: 'T3', artist: 'ArtB', genre: 'Chill' },
  { title: 'T4', artist: 'ArtC', genre: 'Party' },
  { title: 'T5', artist: 'ArtD', genre: 'Lofi' },
  { title: 'T6', artist: 'ArtE', genre: 'Rock' }
];
const cent = computeMobileCentroid(sample);
const out = optimizeMobileFlowTracks(sample);
let adj = 0;
for (let i = 1; i < out.length; i++) if (out[i].artist === out[i - 1].artist) adj++;
console.log(JSON.stringify({ len: out.length, adj, seeds: cent.seedArtists.slice(0, 2) }));
"""
            with tempfile.TemporaryDirectory(prefix="bv_mob_pl_") as jt:
                jp = os.path.join(jt, "mob_flow.js")
                with open(jp, "w", encoding="utf-8") as jf:
                    jf.write(js_mob)
                r = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
            parsed_out = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(parsed_out["len"], 6)
            self.assertEqual(parsed_out["adj"], 0)
            self.assertIn("ArtA", parsed_out["seeds"])

    def test_v185_phase1_android_cover_fallback_metadata_and_fast_resolver(self):
        """Verify Android Phase 1: fast zero-probe initial resolve, /api/cover metadata fallback, library title/artist params, Kotlin & mobile_gui tokens."""
        from unittest.mock import MagicMock, patch
        tmp_dir = tempfile.mkdtemp(prefix="bv_mob_p1_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)

            mp3_path = os.path.join(music_dir, "Bare Artist - Bare Song.mp3")
            with open(mp3_path, "wb") as f:
                f.write(b"ID3" + b"\x00" * 64)

            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            self.assertFalse(api._stream_resolver.verify_range)
            self.assertTrue(api._stream_resolver.probe_on_refresh)

            lib = api.get_library_tracks(music_dir)
            self.assertTrue(lib.get("success"))
            self.assertEqual(len(lib.get("tracks") or []), 1)
            cov_u = lib["tracks"][0]["cover_url"]
            self.assertIn("&title=", cov_u)
            self.assertIn("&artist=", cov_u)

            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 48
            sr_resp = MagicMock(status_code=200)
            sr_resp.json.return_value = {"results": [{"artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg"}]}
            ar_resp = MagicMock(status_code=200, content=fake_jpg, headers={"Content-Type": "image/jpeg"})
            with patch("mobile_server_bridge.requests.get", side_effect=[sr_resp, ar_resp]):
                st, mime, payload = router.get_cover_payload(mp3_path, title="Bare Song", artist="Bare Artist")
            self.assertEqual(st, 200)
            self.assertEqual(mime, "image/jpeg")
            self.assertEqual(payload, fake_jpg)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('uri.getQueryParameter("title")', kt_src)
        self.assertIn('uri.getQueryParameter("artist")', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_src = mf.read()
        for tok in ("syncResolvedCoverInState", "prefetchUpcomingOnlineMobile", "bvCoverTitle", "bvExtCoverStage"):
            self.assertIn(tok, mob_src, f"Expected Android Phase 1 token missing: {tok}")

    def test_v185_phase2_android_automatic_mix_roles_refresh_shift_and_taste_decay(self):
        """Verify Android Phase 2: automatic Daily Mix roles, Refresh-Aware Shift, Create Playlist Blend preserved, 14-day decay, single-skip dampening & time slots."""
        import json
        import re
        import shutil
        import subprocess
        from unittest.mock import MagicMock, patch

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        self.assertNotIn('id="homeMobMixModeToolbar"', mob_html)
        self.assertNotIn('id="mixMobModeToolbar"', mob_html)
        for tok in (
            'data-mob-pl-blend="familiar"',
            'data-mob-pl-blend="balanced"',
            'data-mob-pl-blend="discover"',
            "getMobileTimeSlot",
            "_mobileDecayFactor",
            "recordMobileConvictionBoost",
            "getMobileArtistSlotScore",
            "Fresh Discover Shift",
            "mix_role_label",
        ):
            self.assertIn(tok, mob_html, f"Expected Android Phase 2 token missing: {tok}")

        tmp_dir = tempfile.mkdtemp(prefix="bv_and_p2_")
        try:
            app_dir = os.path.join(tmp_dir, "files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)

            def fake_get(url, params=None, headers=None, timeout=8):
                term = str((params or {}).get("term", "mix")).strip() or "mix"
                base_id = abs(hash(term)) % 100000 * 100
                rows = [
                    {
                        "trackId": base_id + i + 1,
                        "trackName": f"{term} Melody {i+1}",
                        "artistName": f"{term} Artist {(i % 3) + 1}",
                        "collectionName": f"{term} Album {(i % 2) + 1}",
                        "trackTimeMillis": 200000 + i * 1000,
                        "primaryGenreName": term,
                        "artworkUrl100": f"https://img/{base_id + i + 1}",
                    }
                    for i in range(14)
                ]
                r = MagicMock(status_code=200)
                r.json.return_value = {"results": rows}
                return r

            profiles = [
                {"artist": "Arijit Singh", "genre": "Bollywood", "score": 9.0, "slot_score": 4.0},
                {"artist": "The Weeknd", "genre": "Pop", "score": 7.5, "slot_score": 2.0},
                {"artist": "Coldplay", "genre": "Rock", "score": 6.0, "slot_score": 1.0},
            ]
            with patch("discover_service.requests.get", side_effect=fake_get):
                st, dm = router.dispatch_api("POST", "/api/get_daily_mixes", json.dumps({"artist_profiles": profiles, "limit_per_mix": 12, "region": "in"}))
            self.assertEqual(st, 200)
            self.assertTrue(dm.get("success"), dm)
            mixes = dm.get("mixes") or []
            self.assertGreaterEqual(len(mixes), 3)
            self.assertEqual([m.get("mix_role") for m in mixes[:3]], ["familiar", "balanced", "discover"])
            self.assertEqual([m.get("mix_role_label") for m in mixes[:3]], ["Familiar Favorites", "Balanced Blend", "Fresh Discovery"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        node_bin = shutil.which("node")
        if node_bin:
            taste_match = re.search(
                r"(/\* Skip-Aware Mobile Taste Engine.*?\n\s*function getMobileHiddenCount\(\))",
                mob_html,
                re.DOTALL,
            )
            self.assertIsNotNone(taste_match, "Expected Mobile Taste Engine block")
            # Extract up through getMobileArtistSignalAdj cleanly
            sub_block = re.search(
                r"(function cleanTastePart\(raw\).*?function getMobileArtistSignalAdj\(rawArtist,\s*slot\)\s*\{.*?\n\s*\})",
                mob_html,
                re.DOTALL,
            )
            self.assertIsNotNone(sub_block, "Expected upgraded getMobileArtistSignalAdj block")
            js_mob = """
const localStorage = { _m: {}, getItem(k){ return this._m[k] || null; }, setItem(k,v){ this._m[k]=String(v); } };
const App = { tasteSignals: { tracks: {}, artists: {}, slots: { morning: {}, afternoon: {}, evening: {}, night: {} } }, hiddenItems: { tracks: {}, artists: {} } };
""" + sub_block.group(1) + """
loadMobileTasteEngine();
var slot = getMobileTimeSlot();
recordMobileTasteSignal({ title: 'S1', artist: 'ArtistA' }, 'complete');
recordMobileConvictionBoost({ title: 'S1', artist: 'ArtistA' }, 2.0);
var boostedAdj = getMobileArtistSignalAdj('ArtistA', slot);
var boostedSlot = getMobileArtistSlotScore('ArtistA', slot);

recordMobileTasteSignal({ title: 'S2', artist: 'ArtistSkip1' }, 'skip');
var skip1Adj = getMobileArtistSignalAdj('ArtistSkip1', '');
recordMobileTasteSignal({ title: 'S3', artist: 'ArtistSkip1' }, 'skip');
var skip2Adj = getMobileArtistSignalAdj('ArtistSkip1', '');

var ak = getMobileTasteArtistKey('ArtistA');
App.tasteSignals.artists[ak].ts = Date.now() - (14 * 86400000);
App.tasteSignals.slots[slot][ak].ts = Date.now() - (14 * 86400000);
var decayedAdj = getMobileArtistSignalAdj('ArtistA', slot);
console.log(JSON.stringify({ slot: slot, boostedAdj: boostedAdj, boostedSlot: boostedSlot, skip1Adj: skip1Adj, skip2Adj: skip2Adj, decayedAdj: decayedAdj }));
"""
            with tempfile.TemporaryDirectory(prefix="bv_mob_p2_") as jt:
                jp = os.path.join(jt, "mob_taste.js")
                with open(jp, "w", encoding="utf-8") as jf:
                    jf.write(js_mob)
                res_n = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
                self.assertEqual(res_n.returncode, 0, res_n.stderr or res_n.stdout)
            parsed = json.loads(res_n.stdout.strip().splitlines()[-1])
            self.assertIn(parsed["slot"], ("morning", "afternoon", "evening", "night"))
            self.assertGreater(parsed["boostedAdj"], 2.5)
            self.assertGreater(parsed["boostedSlot"], 1.5)
            self.assertAlmostEqual(parsed["skip1Adj"], -0.55, places=2)
            self.assertLess(parsed["skip2Adj"], -2.0)
            self.assertAlmostEqual(parsed["decayedAdj"], parsed["boostedAdj"] * 0.5, delta=0.15)

    def test_v185_phase3_android_spotify_home_mix_cards_and_clean_trending(self):
        """Verify Android Phase 3: Visual Mood & Smart Vault Mix Cards, clean single-region Home Trending, Artist Hub CTA, and shared service parity."""
        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for old_clutter in ('id="homeMoodPills"', 'id="homeSmartVaultRules"', 'class="home-region-strip"'):
            self.assertNotIn(old_clutter, mob_html, f"Clutter element should be removed in Android Phase 3: {old_clutter}")

        for tok in (
            'id="homeMoodSection"',
            'id="homeSmartVaultSection"',
            'id="homeBecauseArtistBtn"',
            'id="homeTrendingSub"',
            "openMobileMoodCardMix(",
            "playMobileMoodCardMix(",
            "openMobileSmartVaultCardMix(",
            "playMobileSmartVaultRuleMix(",
            "App._mobMoodCache",
            "Offline Smart Mixes",
        ):
            self.assertIn(tok, mob_html, f"Expected Phase 3 Android token missing: {tok}")

    def test_v185_stream_failover_probe_timeout_redirector_and_kotlin_bridge(self):
        """Verify Android stream reliability fix: probe timeout fails, cluster/redirector cmo=pf=1 failover, Kotlin promotion & frontend CDN backup."""
        import time
        from unittest.mock import patch
        import requests as req_mod
        from stream_resolver import OnlineStreamResolver

        resolver = OnlineStreamResolver(verify_range=True)
        with patch.object(resolver._session, "get", side_effect=req_mod.exceptions.ConnectTimeout("dead edge")):
            self.assertFalse(resolver._probe_stream_url("https://rr1---sn-ci5gup-25ud.googlevideo.com/videoplayback?expire=1", force_probe=True))

        gv_url = "https://rr1---sn-ci5gup-25ud.googlevideo.com/videoplayback?expire=999&mn=sn-ci5gup-25ud,sn-h5576nsd"
        fallbacks = OnlineStreamResolver.build_fallback_urls(gv_url)
        self.assertIn("redirector.googlevideo.com/videoplayback", fallbacks[1])
        self.assertIn("cmo=pf=1", fallbacks[1])

        resolver.mark_host_unhealthy(gv_url)
        next_ordered = resolver.ordered_stream_candidates(
            "https://rr2---sn-ci5gup-25u6.googlevideo.com/videoplayback?expire=999&mn=sn-ci5gup-25u6,sn-cvh7kn6z"
        )
        self.assertIn("redirector.googlevideo.com", next_ordered[0])

        tmp_dir = tempfile.mkdtemp(prefix="bv_mob_failover_")
        try:
            app_dir = os.path.join(tmp_dir, "app_files")
            music_dir = os.path.join(tmp_dir, "music")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(music_dir, exist_ok=True)
            api = AndroidAppAPI(app_files_dir=app_dir, default_music_dir=music_dir)
            router = BeatVaultLocalRouter(api=api, static_root=MOBILE_GUI_DIR)
            import mobile_server_bridge
            prev_router = mobile_server_bridge._router_instance
            mobile_server_bridge._router_instance = router
            try:
                api._stream_resolver._targets["k1"] = {
                    "url": gv_url,
                    "fallback_urls": fallbacks[1:],
                    "headers": {},
                    "mime": "audio/mp4",
                    "ts": time.time(),
                    "title": "Test",
                    "artist": "Art",
                    "track_id": "1",
                    "direct_url": "",
                    "cache_key": "art|test",
                }
                tgt_json = json.loads(mobile_server_bridge.get_online_stream_target_json("k1", False))
                self.assertTrue(tgt_json["found"])
                self.assertTrue(tgt_json.get("fallback_urls"))
                ok = mobile_server_bridge.promote_online_stream_target("k1", "https://rr5---sn-cvh7kn6z.googlevideo.com/videoplayback?expire=999", gv_url)
                self.assertTrue(ok)
                tgt_after = json.loads(mobile_server_bridge.get_online_stream_target_json("k1", False))
                self.assertIn("sn-cvh7kn6z", tgt_after["url"])
            finally:
                mobile_server_bridge._router_instance = prev_router
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        for kt_tok in ("openOnlineStreamWithFailover", "promoteOnlineStreamTarget", "fallback_urls", "sameHostOrGoogleVideo"):
            self.assertIn(kt_tok, kt_src, f"Expected Android Kotlin failover token missing: {kt_tok}")

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        self.assertIn("_resolvedCdnUrl", mob_html)
        self.assertIn("_directCdnAttempted", mob_html)

    def test_v185_android_playlist_first_home_and_happy_eyeballs_ydl(self):
        """Verify Android Playlist-First Home UI, Artist/Charts backend API, Kotlin bridge allowlist, and _attach_fast_https_to_ydl."""
        import yt_dlp
        from stream_resolver import _attach_fast_https_to_ydl, _FastHTTPSConnectionPool
        from discover_service import DiscoverService

        _attach_fast_https_to_ydl(None)
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            _attach_fast_https_to_ydl(ydl)
            rh = ydl._request_director.handlers.get("Requests")
            self.assertIsNotNone(rh)
            self.assertTrue(getattr(rh._create_instance, "_bv_he_wrapped", False))
            sess = rh._create_instance(ydl.cookiejar)
            try:
                adapter = sess.adapters.get("https://")
                pm = getattr(adapter, "poolmanager", None)
                if _FastHTTPSConnectionPool is not None and pm is not None:
                    self.assertIs(pm.pool_classes_by_scheme.get("https"), _FastHTTPSConnectionPool)
            finally:
                sess.close()

        class _FakeResp:
            status_code = 200
            def __init__(self, payload):
                self._payload = payload
            def json(self):
                return self._payload

        def fake_http_get(url, params=None, **kwargs):
            term = str((params or {}).get("term") or "Music").strip()
            art = "Retro Star" if "hits" in term.lower() else term
            return _FakeResp({
                "results": [
                    {
                        "trackId": 200 + i,
                        "trackName": f"{term} Track {i}",
                        "artistName": art,
                        "collectionName": "Album",
                        "primaryGenreName": "Pop",
                        "trackTimeMillis": 185000,
                        "artworkUrl100": f"https://img/i_{i}_100x100bb.jpg",
                        "previewUrl": "https://prev/2.m4a",
                        "trackViewUrl": "https://music.apple.com/track/2",
                    }
                    for i in range(4)
                ]
            })

        svc = DiscoverService()
        with patch.object(svc, "_fetch_rss_trending", return_value=[
            {"id": f"tr_{i}", "title": f"Trend {i}", "artist": f"Artist {i}", "cover_url": f"https://img/{i}.jpg", "genre": "Pop", "duration_str": "3:10"}
            for i in range(5)
        ]), patch.object(svc, "_http_get", side_effect=fake_http_get):
            res = svc.get_home_playlists(
                seed_artists=["Shreya Ghoshal", "Hidden Artist"],
                seed_genres=["Bollywood"],
                avoid_artists=["Hidden Artist"],
                region="in",
                local_tracks=[{"id": "l1", "title": "Local Hit", "artist": "Shreya Ghoshal", "genre": "Bollywood", "cover_url": "https://img/l1.jpg"}],
                variation=0,
            )
        self.assertTrue(res["success"])
        fav_names = [a["name"] for a in res["favorite_artists"]]
        self.assertIn("Shreya Ghoshal", fav_names)
        self.assertNotIn("Hidden Artist", fav_names)
        self.assertGreaterEqual(len(res["artist_mixes"]), 1)
        self.assertGreaterEqual(len(res["charts_playlists"]), 1)

        self.assertTrue(hasattr(AndroidAppAPI, "get_home_playlists"))
        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "python", "mobile_server_bridge.py"), encoding="utf-8") as bf:
            bridge_src = bf.read()
        self.assertIn('"/api/get_home_playlists"', bridge_src)

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "java", "com", "beatvault", "android", "MainActivity.kt"), encoding="utf-8") as kt:
            kt_src = kt.read()
        self.assertIn('"/api/get_home_playlists"', kt_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()
        for tok in (
            'id="homeArtistsSection"',
            'id="homeArtistsList"',
            'id="homeChartsPlaylistsSection"',
            'id="homeChartsPlaylistsList"',
            'data-consolidated="made-for-you"',
            "loadMobileHomePlaylists(",
            "refreshMobilePersonalHub(",
            "buildMobileMadeForYouPlaylists(",
            "createMobilePlaylistCard(",
            "createMobileArtistCircleCard(",
            "m.kind === 'artist_mix'",
            "m.kind === 'chart_mix'",
        ):
            self.assertIn(tok, mob_html, f"Expected Android Playlist-First Home token missing: {tok}")

    def test_v185_android_sliding_5_song_prefetch_and_45s_standby_lead(self):
        """Verify Android 45s standby prebuffer lead, >48s seek guard, deck transition call, and sliding 5-song prefetch window."""
        import shutil
        import subprocess
        import tempfile

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            "var prefetchLeadSec = dur > 52 ? 45.0 : Math.max(8, dur * 0.72);",
            "(liveDur - target) > 48 && App.player._standbyPreload",
            "function collectUpcomingPrefetchTargetsMobile(maxAhead)",
            "prefetchUpcomingOnlineMobile(5)",
        ):
            self.assertIn(tok, mob_html, f"Expected Android 5-song/45s prefetch token missing: {tok}")

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js required to validate Android sliding prefetch behavior")

        start = mob_html.index("async function prefetchOnlineStream(track) {")
        end = mob_html.index("function getTrackStableKey(t) {", start)
        snippet = mob_html[start:end]
        js_harness = """
const queue = Array.from({ length: 9 }, (_, i) => ({ id: 'm_' + i, title: 'Track ' + i, artist: 'Singer ' + i }));
const fetched = [];
const App = {
  upNextQueue: [],
  player: { queue, index: 0, repeat: 'off', sleepMode: 'off', _prefetchRunId: 0 }
};
function sameTrackRef(a, b) { return Boolean(a && b && a.title === b.title); }
function formatTime(s) { return String(s); }
function findMatchingVaultTrack() { return null; }
async function apiPost(_ep, body) {
  fetched.push(body.title);
  return { success: true, stream_url: '/api/online_stream?k=' + encodeURIComponent(body.title), cdn_url: 'https://cdn/' + encodeURIComponent(body.title), duration: 210 };
}
""" + snippet + """
(async () => {
  prefetchUpcomingOnlineMobile(5);
  await new Promise(r => setTimeout(r, 40));
  const afterT0 = fetched.slice();

  App.player.index = 1;
  prefetchUpcomingOnlineMobile(5);
  await new Promise(r => setTimeout(r, 40));
  const afterT1 = fetched.slice();

  App.player.index = 4;
  prefetchUpcomingOnlineMobile(5);
  await new Promise(r => setTimeout(r, 40));
  const afterT4 = fetched.slice();

  console.log(JSON.stringify({ afterT0, afterT1, afterT4 }));
})();
"""
        with tempfile.TemporaryDirectory(prefix="bv_mob_pf5_") as td:
            jp = os.path.join(td, "mob_pf5.js")
            with open(jp, "w", encoding="utf-8") as jf:
                jf.write(js_harness)
            res = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(parsed["afterT0"], ["Track 1", "Track 2", "Track 3", "Track 4", "Track 5"])
        self.assertEqual(parsed["afterT1"], ["Track 1", "Track 2", "Track 3", "Track 4", "Track 5", "Track 6"])
        self.assertEqual(parsed["afterT4"], ["Track 1", "Track 2", "Track 3", "Track 4", "Track 5", "Track 6", "Track 7", "Track 8"])

    def test_v185_android_always_on_playlist_thumbnails_and_cover_proxy(self):
        """Verify Android always-on BeatVaultMixArt v2, /api/cover proxy fallback, local artist avatar retention, and mood prewarm."""
        import hashlib
        import json
        import shutil
        import subprocess
        import tempfile

        desktop_disc = os.path.abspath(os.path.join(ANDROID_DIR, "..", "discover_service.py"))
        android_disc = os.path.join(ANDROID_DIR, "app", "src", "main", "python", "discover_service.py")
        with open(desktop_disc, "rb") as df, open(android_disc, "rb") as af:
            self.assertEqual(hashlib.sha256(df.read()).hexdigest(), hashlib.sha256(af.read()).hexdigest())

        with open(os.path.join(ANDROID_DIR, "app", "src", "main", "python", "mobile_server_bridge.py"), encoding="utf-8") as bf:
            bridge_src = bf.read()
        self.assertIn('"User-Agent": "Mozilla/5.0 (Linux; Android 14)', bridge_src)

        with open(os.path.join(MOBILE_GUI_DIR, "index.html"), encoding="utf-8") as mf:
            mob_html = mf.read()

        for tok in (
            "function applyMobileCoverFallback(",
            "_collectCandidates:",
            "_loadImgWithProxy:",
            "_drawCoverCrop:",
            "function getMobileMoodCoverPool(",
            "async function prewarmAllMobileMoodCovers(",
            "/api/cover?remote=",
        ):
            self.assertIn(tok, mob_html, f"Expected Android thumbnail token missing: {tok}")

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js required to validate Android BeatVaultMixArt v2")

        start = mob_html.index("window.BeatVaultMixArt = {")
        next_marker = mob_html.index("hydrateEl:", start)
        block_end = mob_html.index("};", next_marker) + 2
        mix_art_src = mob_html[start:block_end].replace("window.BeatVaultMixArt =", "var BeatVaultMixArt =", 1)

        js_harness = """
var drawCalls = 0;
var document = {
  createElement: function () {
    return {
      width: 0,
      height: 0,
      getContext: function () {
        var grad = { addColorStop: function () {} };
        return {
          createLinearGradient: function () { return grad; },
          createRadialGradient: function () { return grad; },
          measureText: function (s) { return { width: String(s || '').length * 8 }; },
          fillRect: function () {}, beginPath: function () {}, moveTo: function () {}, lineTo: function () {},
          arc: function () {},
          arcTo: function (x1, y1, x2, y2, r) { if (!(r >= 0)) throw new Error('Negative arcTo radius: ' + r); },
          closePath: function () {}, fill: function () {},
          stroke: function () {}, save: function () {}, restore: function () {}, fillText: function () {}, drawImage: function () {}
        };
      },
      toDataURL: function () { drawCalls++; return 'data:image/jpeg;base64,TU9CX0FSVF8=' + drawCalls; }
    };
  }
};
""" + mix_art_src + """
var u1 = BeatVaultMixArt.getSyncCoverUrl({ badge: 'MOOD', title: 'Chill', accent: '#10b981', covers: ['https://a/1.jpg'] });
var u2 = BeatVaultMixArt.getSyncCoverUrl({ badge: 'MOOD', title: 'Chill', accent: '#10b981', covers: ['https://a/2.jpg'] });
var uClean = BeatVaultMixArt.getSyncCoverUrl({ badge: 'PLAYLIST', title: 'Chill', accent: '#10b981', showLabel: false });
var uMade = BeatVaultMixArt.getSyncCoverUrl({ badge: 'MIX', title: 'Made For You', accent: '#10b981', size: 110, showLabel: false });
var cands = BeatVaultMixArt._collectCandidates({ tracks: [{ title: 'Kesariya', artist: 'Arijit' }] });
console.log(JSON.stringify({ distinctCacheKeys: u1 !== u2 && u1 !== uClean && Boolean(uMade), candsUrl: cands[0] && cands[0].url }));
"""
        with tempfile.TemporaryDirectory(prefix="bv_mob_art_") as td:
            jp = os.path.join(td, "mob_art.js")
            with open(jp, "w", encoding="utf-8") as jf:
                jf.write(js_harness)
            res = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertTrue(parsed["distinctCacheKeys"], parsed)
        self.assertIn("/api/cover?title=Kesariya&artist=Arijit&fallback=1", parsed["candsUrl"])


if __name__ == "__main__":
    unittest.main()
