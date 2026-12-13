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
from updater import UpdateChecker  # noqa: E402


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
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def test_settings_persistence_and_clamping_across_restart(self):
        api1 = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        initial = api1.get_settings()
        self.assertTrue(initial["success"])
        self.assertEqual(initial["app_version"], "1.7.0")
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
                self.assertEqual(health["version"], "1.7.0")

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
        srv = BeatVaultMobileServer(api=api, static_root=MOBILE_GUI_DIR, port=0)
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

    def test_in_app_apk_update_download_and_cache_reuse(self):
        fake_apk = b"PK\x03\x04" + (b"\x00" * 2048)

        class FakeStreamResp:
            def __init__(self, chunks, status_code=200):
                self._chunks = chunks
                self.status_code = status_code
                total = sum(len(c) for c in chunks)
                self.headers = {"content-length": str(total)}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def iter_content(self, chunk_size=65536):
                for c in self._chunks:
                    yield c

        api = AndroidAppAPI(app_files_dir=self.files_dir, default_music_dir=self.music_dir)
        srv = BeatVaultMobileServer(api=api, static_root=MOBILE_GUI_DIR, port=0)
        port = srv.start()
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with patch("android_api.requests.get", return_value=FakeStreamResp([fake_apk[:1024], fake_apk[1024:]])) as mock_get:
                req = urllib.request.Request(
                    f"{base}/api/download_app_update",
                    data=json.dumps({
                        "download_url": "https://example.com/BeatVault-v1.8.0-android-debug.apk",
                        "version": "1.8.0",
                        "expected_size": len(fake_apk),
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    start_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(start_res["success"])

                if api._update_thread:
                    api._update_thread.join(timeout=5)

                with urllib.request.urlopen(f"{base}/api/get_update_download_status") as resp:
                    st = json.loads(resp.read().decode("utf-8"))["download"]
                    self.assertEqual(st["status"], "ready")
                    self.assertEqual(st["percent"], 100.0)
                    self.assertTrue(os.path.isfile(st["file_path"]))
                    self.assertEqual(os.path.getsize(st["file_path"]), len(fake_apk))

                # Second trigger reuses valid cached APK without hitting network
                req2 = urllib.request.Request(
                    f"{base}/api/download_app_update",
                    data=json.dumps({
                        "download_url": "https://example.com/BeatVault-v1.8.0-android-debug.apk",
                        "version": "1.8.0",
                        "expected_size": len(fake_apk),
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req2) as resp:
                    cached_res = json.loads(resp.read().decode("utf-8"))["download"]
                    self.assertEqual(cached_res["status"], "ready")
                    self.assertTrue(cached_res["cached"])
                self.assertEqual(mock_get.call_count, 1)

            # Corrupt non-ZIP payload is rejected safely
            with patch("android_api.requests.get", return_value=FakeStreamResp([b"<html>bad</html>"])):
                bad = api.download_app_update("https://example.com/BeatVault-v1.9.0-android-debug.apk", version="1.9.0")
                self.assertTrue(bad["success"])
                if api._update_thread:
                    api._update_thread.join(timeout=5)
                bad_st = api.get_update_download_status()["download"]
                self.assertEqual(bad_st["status"], "error")
                self.assertIn("not a valid", bad_st["error"].lower())
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
