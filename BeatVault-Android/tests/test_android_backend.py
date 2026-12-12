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
from unittest.mock import patch

ANDROID_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PYTHON_SRC_DIR = os.path.join(ANDROID_DIR, "app", "src", "main", "python")
MOBILE_GUI_DIR = os.path.join(ANDROID_DIR, "app", "src", "main", "assets", "mobile_gui")

if PYTHON_SRC_DIR not in sys.path:
    sys.path.insert(0, PYTHON_SRC_DIR)

import ffmpeg_bridge  # noqa: E402
from android_api import AndroidAppAPI  # noqa: E402
from downloader import DownloadWorker  # noqa: E402
from mobile_server_bridge import BeatVaultMobileServer  # noqa: E402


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
        ffmpeg_bridge.set_android_mediastore_exporter(None)
        ffmpeg_bridge.set_android_foreground_notifier(None)
        ffmpeg_bridge.set_android_asset_reader(None)
        ffmpeg_bridge.set_android_connectivity_checker(None)
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def test_settings_persistence_and_clamping_across_restart(self):
        api1 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        initial = api1.get_settings()
        self.assertTrue(initial["success"])
        self.assertEqual(initial["app_version"], "1.6.9")
        self.assertEqual(initial["settings"]["target_quality"], "mp3")
        self.assertEqual(initial["settings"]["audio_quality"], "192")
        self.assertEqual(initial["settings"]["theme_accent"], "green")

        saved = api1.save_settings({
            "themeAccent": "cyan",
            "embedLyrics": False,
            "targetQuality": "flac",
            "audioQuality": "320",
            "concurrency": 99,
            "wifiOnly": True,
        })
        self.assertTrue(saved["success"])

        # Re-instantiate API cleanly (simulating Android process restart)
        api2 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        reloaded = api2.get_settings()["settings"]
        self.assertEqual(reloaded["theme_accent"], "cyan")
        self.assertEqual(reloaded["themeAccent"], "cyan")
        self.assertFalse(reloaded["embed_lyrics"])
        self.assertEqual(reloaded["target_quality"], "flac")
        self.assertEqual(reloaded["audio_quality"], "320")
        self.assertEqual(reloaded["concurrency"], 4)
        self.assertTrue(reloaded["wifi_only"])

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
        srv = BeatVaultMobileServer(api=api, static_root=MOBILE_GUI_DIR, port=0)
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
                self.assertEqual(health["version"], "1.6.9")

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


if __name__ == "__main__":
    unittest.main()
