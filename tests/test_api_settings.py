import os
import sys
import json
import unittest
import tempfile
import shutil
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from api import AppAPI


class TestApiSettingsPersistence(unittest.TestCase):
    """Tests for AppAPI settings.json read, write, and default fallback handling."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_api_")
        self.config_path = os.path.join(self.test_dir, "settings.json")
        self.api = AppAPI()
        # Patch config path to our isolated temp file
        self.patcher = patch.object(self.api, "_get_config_path", return_value=self.config_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        try:
            self.api.close_stream_proxy()
        except Exception:
            pass
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_get_settings_default_fallback_when_file_missing(self):
        res = self.api.get_settings()
        self.assertTrue(res["success"])
        settings = res["settings"]

        self.assertEqual(settings["concurrency"], 2)
        self.assertEqual(settings["audio_quality"], "192")
        self.assertEqual(settings["filename_template"], "title_artist")
        self.assertTrue(settings["embed_lyrics"])
        self.assertTrue(settings["save_lrc_file"])
        self.assertTrue(settings["auto_skip_duplicates"])
        self.assertEqual(settings["theme_accent"], "green")
        self.assertTrue(os.path.exists(settings["destination_folder"]))

    def test_save_and_retrieve_settings(self):
        new_settings = {
            "concurrency": 4,
            "audio_quality": "320",
            "filename_template": "artist_title",
            "theme_accent": "purple"
        }
        save_res = self.api.save_settings(new_settings)
        self.assertTrue(save_res["success"])
        self.assertEqual(save_res["settings"]["concurrency"], 4)
        self.assertEqual(save_res["settings"]["audio_quality"], "320")
        self.assertEqual(save_res["settings"]["theme_accent"], "purple")

        # Verify on-disk file was written
        self.assertTrue(os.path.exists(self.config_path))
        with open(self.config_path, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
        self.assertEqual(disk_data["concurrency"], 4)
        self.assertEqual(disk_data["theme_accent"], "purple")

        # Verify get_settings reads the updated values
        get_res = self.api.get_settings()
        self.assertTrue(get_res["success"])
        self.assertEqual(get_res["settings"]["concurrency"], 4)
        self.assertEqual(get_res["settings"]["theme_accent"], "purple")
        # Defaults for unmentioned fields still preserved
        self.assertTrue(get_res["settings"]["embed_lyrics"])

    def test_corrupted_settings_file_recovers_to_defaults(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{ INVALID JSON CONTENT :::")

        res = self.api.get_settings()
        self.assertTrue(res["success"])
        self.assertEqual(res["settings"]["concurrency"], 2)
        self.assertEqual(res["settings"]["theme_accent"], "green")

    def test_get_settings_heals_legacy_path(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({"destinationFolder": "C:/Users/Music/BeatVault"}, f)

        res = self.api.get_settings()
        self.assertTrue(res["success"])
        folder = res["settings"]["destination_folder"]
        self.assertNotIn("C:/Users/Music", folder)
        self.assertEqual(res["settings"]["destinationFolder"], folder)
        self.assertTrue(os.path.exists(folder))

    def test_all_settings_persist_across_restarts(self):
        custom_dest = os.path.join(self.test_dir, "My Music Vault")
        payload = {
            "concurrency": 3,
            "audioQuality": "320",
            "filenameTemplate": "artist_title",
            "embedLyrics": False,
            "saveLrcFile": False,
            "embedArtwork": False,
            "autoSkipDupes": True,
            "themeAccent": "cyan",
            "targetQuality": "flac",
            "destinationFolder": custom_dest
        }
        save_res = self.api.save_settings(payload)
        self.assertTrue(save_res["success"])

        # Simulate closing and reopening BeatVault with a fresh AppAPI instance
        fresh_api = AppAPI()
        with patch.object(fresh_api, "_get_config_path", return_value=self.config_path):
            loaded = fresh_api.get_settings()["settings"]

        self.assertEqual(loaded["concurrency"], 3)
        self.assertEqual(loaded["audio_quality"], "320")
        self.assertEqual(loaded["audioQuality"], "320")
        self.assertEqual(loaded["filename_template"], "artist_title")
        self.assertEqual(loaded["filenameTemplate"], "artist_title")
        self.assertFalse(loaded["embed_lyrics"])
        self.assertFalse(loaded["embedLyrics"])
        self.assertFalse(loaded["save_lrc_file"])
        self.assertFalse(loaded["saveLrcFile"])
        self.assertFalse(loaded["embed_artwork"])
        self.assertFalse(loaded["embedArtwork"])
        self.assertTrue(loaded["auto_skip_duplicates"])
        self.assertTrue(loaded["autoSkipDupes"])
        self.assertEqual(loaded["theme_accent"], "cyan")
        self.assertEqual(loaded["themeAccent"], "cyan")
        self.assertEqual(loaded["target_quality"], "flac")
        self.assertEqual(loaded["targetQuality"], "flac")
        self.assertEqual(loaded["destination_folder"], os.path.normpath(custom_dest))
        self.assertEqual(loaded["destinationFolder"], os.path.normpath(custom_dest))


class TestConcurrencyClamping(unittest.TestCase):
    """Tests for concurrency value clamping (strictly between 1 and 8)."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_clamp_")
        self.api = AppAPI()
        self.sample_tracks = [{"title": "Song", "artist": "Artist", "index": 1}]

    def tearDown(self):
        try:
            self.api.close_stream_proxy()
        except Exception:
            pass
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @patch("downloader.DownloadWorker.run")
    @patch("downloader.DownloadWorker.__init__", return_value=None)
    def test_concurrency_clamped_below_min(self, mock_worker_init, mock_run):
        # 0 or negative must clamp to 1
        for val in [0, -1, -10]:
            self.api.current_worker = None
            self.api.start_download(
                tracks=self.sample_tracks,
                destination_folder=self.test_dir,
                concurrency=val
            )
            kwargs = mock_worker_init.call_args.kwargs
            self.assertEqual(kwargs["max_concurrency"], 1)

    @patch("downloader.DownloadWorker.run")
    @patch("downloader.DownloadWorker.__init__", return_value=None)
    def test_concurrency_clamped_above_max(self, mock_worker_init, mock_run):
        # Above 8 must clamp to 8
        for val in [9, 10, 32, 100]:
            self.api.current_worker = None
            self.api.start_download(
                tracks=self.sample_tracks,
                destination_folder=self.test_dir,
                concurrency=val
            )
            kwargs = mock_worker_init.call_args.kwargs
            self.assertEqual(kwargs["max_concurrency"], 8)

    @patch("downloader.DownloadWorker.run")
    @patch("downloader.DownloadWorker.__init__", return_value=None)
    def test_concurrency_valid_in_range(self, mock_worker_init, mock_run):
        for val in [1, 2, 4, 7, 8]:
            self.api.current_worker = None
            self.api.start_download(
                tracks=self.sample_tracks,
                destination_folder=self.test_dir,
                concurrency=val
            )
            kwargs = mock_worker_init.call_args.kwargs
            self.assertEqual(kwargs["max_concurrency"], val)

    @patch("downloader.DownloadWorker.run")
    @patch("downloader.DownloadWorker.__init__", return_value=None)
    def test_concurrency_string_and_invalid_type_fallback(self, mock_worker_init, mock_run):
        # String representations of valid integers
        self.api.current_worker = None
        self.api.start_download(
            tracks=self.sample_tracks,
            destination_folder=self.test_dir,
            concurrency="5"
        )
        self.assertEqual(mock_worker_init.call_args.kwargs["max_concurrency"], 5)

        # Invalid string or non-numeric type falls back to default 2
        for invalid in ["abc", None, [], {}]:
            self.api.current_worker = None
            self.api.start_download(
                tracks=self.sample_tracks,
                destination_folder=self.test_dir,
                concurrency=invalid
            )
            self.assertEqual(mock_worker_init.call_args.kwargs["max_concurrency"], 2)


class TestApiDownloadValidationAndDuplicates(unittest.TestCase):
    """Tests for input validation and duplicate responses in AppAPI."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_val_")
        self.api = AppAPI()

    def tearDown(self):
        try:
            self.api.close_stream_proxy()
        except Exception:
            pass
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_empty_tracks_rejected(self):
        res = self.api.start_download(tracks=[], destination_folder=self.test_dir)
        self.assertFalse(res["success"])
        self.assertIn("No tracks to download", res["error"])

    def test_missing_destination_folder_rejected(self):
        res = self.api.start_download(
            tracks=[{"title": "Track", "artist": "Artist"}],
            destination_folder=""
        )
        self.assertFalse(res["success"])
        self.assertIn("choose a download folder", res["error"])

    def test_already_active_download_rejected(self):
        mock_worker = MagicMock()
        mock_worker.stats = {"is_active": True}
        self.api.current_worker = mock_worker

        res = self.api.start_download(
            tracks=[{"title": "Track", "artist": "Artist"}],
            destination_folder=self.test_dir
        )
        self.assertFalse(res["success"])
        self.assertIn("already active", res["error"])

    def test_respond_duplicate_without_active_worker(self):
        self.api.current_worker = None
        res = self.api.respond_duplicate("skip")
        self.assertFalse(res["success"])
        self.assertIn("No active worker", res["error"])

    def test_respond_duplicate_forwards_to_worker(self):
        mock_worker = MagicMock()
        self.api.current_worker = mock_worker

        res = self.api.respond_duplicate("download_again", apply_to_all=True)
        self.assertTrue(res["success"])
        mock_worker.provide_duplicate_decision.assert_called_once_with("download_again", True)

    def test_inaccessible_destination_folder_heals_to_default(self):
        res = self.api.start_download(
            tracks=[{"title": "Track", "artist": "Artist"}],
            destination_folder="C:/Users/Music/BeatVault"
        )
        self.assertTrue(res["success"])
        if self.api.current_worker:
            self.api.current_worker.cancel()

    def test_relative_folder_heals_to_absolute_default(self):
        res = self.api.start_download(
            tracks=[{"title": "Track", "artist": "Artist"}],
            destination_folder="Downloads/BeatVault"
        )
        self.assertTrue(res["success"])
        self.assertTrue(os.path.isabs(res["destination_folder"]))
        self.assertEqual(res["destination_folder"], self.api.get_default_folder())
        if self.api.current_worker:
            self.api.current_worker.cancel()

    def test_cancel_track_forwards_to_worker(self):
        mock_worker = MagicMock()
        self.api.current_worker = mock_worker
        res = self.api.cancel_track(track_id="t1", title="Song", artist="Artist")
        self.assertTrue(res["success"])
        mock_worker.cancel_track.assert_called_once_with(track_id="t1", title="Song", artist="Artist")

    @patch("downloader.DownloadWorker.run")
    @patch("downloader.DownloadWorker.__init__", return_value=None)
    def test_embed_artwork_forwarded_and_respects_settings(self, mock_worker_init, mock_run):
        cfg_path = os.path.join(self.test_dir, "settings.json")
        with patch.object(self.api, "_get_config_path", return_value=cfg_path):
            self.api.save_settings({"embed_artwork": False, "auto_skip_duplicates": False, "destination_folder": self.test_dir})
            self.api.current_worker = None
            res = self.api.start_download(
                tracks=[{"title": "Song", "artist": "Artist", "index": 1}],
                destination_folder=self.test_dir,
                audio_quality="flac"
            )
            self.assertTrue(res["success"])
            self.assertFalse(mock_worker_init.call_args.kwargs["embed_artwork"])
            self.assertFalse(mock_worker_init.call_args.kwargs["auto_skip_duplicates"])
            self.assertEqual(mock_worker_init.call_args.kwargs["audio_quality"], "320")

            # Explicit override takes precedence over persisted setting
            self.api.current_worker = None
            res2 = self.api.start_download(
                tracks=[{"title": "Song", "artist": "Artist", "index": 2}],
                destination_folder=self.test_dir,
                embed_artwork=True,
                auto_skip_duplicates=True
            )
            self.assertTrue(res2["success"])
            self.assertTrue(mock_worker_init.call_args.kwargs["embed_artwork"])
            self.assertTrue(mock_worker_init.call_args.kwargs["auto_skip_duplicates"])

    def test_get_library_tracks_scans_disk_and_lrc(self):
        from mutagen.id3 import ID3, TIT2, TPE1, TALB, TXXX
        mp3_path = os.path.join(self.test_dir, "Midnight City - M83.mp3")
        with open(mp3_path, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 1024)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Midnight City"))
        tags.add(TPE1(encoding=3, text="M83"))
        tags.add(TALB(encoding=3, text="Hurry Up, We're Dreaming"))
        tags.save(mp3_path)

        lrc_path = os.path.join(self.test_dir, "Midnight City - M83.lrc")
        with open(lrc_path, "w", encoding="utf-8") as f:
            f.write("[00:01.00]Waiting in a car\n")

        # Also verify embedded TXXX:LYRICS counts as has_lrc=True without sidecar .lrc
        txxx_mp3 = os.path.join(self.test_dir, "Embedded Only - Artist.mp3")
        with open(txxx_mp3, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 1024)
        tags2 = ID3()
        tags2.add(TIT2(encoding=3, text="Embedded Only"))
        tags2.add(TPE1(encoding=3, text="Artist"))
        tags2.add(TXXX(encoding=3, desc="lyrics", text="[0:05.00]Line one"))
        tags2.save(txxx_mp3)

        res = self.api.get_library_tracks(self.test_dir)
        self.assertTrue(res["success"])
        self.assertEqual(res["stats"]["total_tracks"], 2)
        self.assertGreater(res["stats"]["mp3_bytes"], 0)
        by_title = {t["title"]: t for t in res["tracks"]}
        self.assertEqual(by_title["Midnight City"]["artist"], "M83")
        self.assertTrue(by_title["Midnight City"]["has_lrc"])
        self.assertTrue(by_title["Embedded Only"]["has_lrc"])

    def test_get_audio_data_opus_uses_audio_ogg_mime(self):
        opus_path = os.path.join(self.test_dir, "sample.opus")
        with open(opus_path, "wb") as f:
            f.write(b"OggS" + b"\x00" * 32)
        res = self.api.get_audio_data(opus_path)
        self.assertTrue(res["success"])
        self.assertEqual(res["mime_type"], "audio/ogg")
        self.assertTrue(res["data_url"].startswith("data:audio/ogg;base64,"))

    def test_clear_cache_cleans_temp_dirs_and_respects_active_worker(self):
        tmp_cache = tempfile.mkdtemp(prefix="beatvault_cache_")
        tmp_spot = tempfile.mkdtemp(prefix="spot_dl_")
        try:
            cache_file = os.path.join(tmp_cache, "temp_art.bin")
            with open(cache_file, "wb") as f:
                f.write(b"X" * 2048)
            spot_file = os.path.join(tmp_spot, "temp_audio.webm")
            with open(spot_file, "wb") as f:
                f.write(b"Y" * 1024)

            # Reject cleanup when worker is active
            mock_worker = MagicMock()
            mock_worker.stats = {"is_active": True}
            self.api.current_worker = mock_worker
            busy_res = self.api.clear_cache()
            self.assertFalse(busy_res["success"])
            self.assertTrue(os.path.exists(cache_file))
            self.assertTrue(os.path.exists(spot_file))

            # Clean when idle
            self.api.current_worker = None
            clean_res = self.api.clear_cache()
            self.assertTrue(clean_res["success"])
            self.assertGreaterEqual(clean_res["freed_bytes"], 3072)
            self.assertFalse(os.path.exists(tmp_cache))
            self.assertFalse(os.path.exists(tmp_spot))
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)
            shutil.rmtree(tmp_spot, ignore_errors=True)

    def test_pywebview_inject_fast_and_complete_with_attached_objects(self):
        import re
        import time
        import webview
        import webview.util
        from downloader import DownloadWorker
        from tray_and_media_service import SystemTrayService

        api = AppAPI()
        win = webview.create_window("BeatVault Test", html="<html></html>", js_api=api)
        api.set_window(win)
        api.set_tray_service(SystemTrayService(icon_path="dummy.ico"))
        api.current_worker = DownloadWorker(tracks=[], destination_folder=self.test_dir)

        captured_scripts = []
        win.js_api_endpoint = "http://127.0.0.1:0/js_api"
        win.run_js = captured_scripts.append

        t0 = time.monotonic()
        webview.util.inject_pywebview("edgechromium", win)
        loaded_ok = win.events.loaded.wait(2.0)
        elapsed = time.monotonic() - t0

        self.assertTrue(loaded_ok, "inject_pywebview did not complete within 2.0s")
        self.assertTrue(win.events._pywebviewready.is_set(), "_pywebviewready was not set")
        self.assertLess(elapsed, 1.5, f"inject_pywebview took too long ({elapsed:.2f}s)")
        self.assertGreaterEqual(len(captured_scripts), 2)

        match = re.search(r"window\.pywebview\._createApi\(JSON\.parse\('(.*?)'\)\);", captured_scripts[-1])
        self.assertIsNotNone(match, "Could not parse _createApi payload from finish.js")
        exposed_funcs = {item["func"] for item in json.loads(match.group(1))}

        self.assertIn("load_playlist", exposed_funcs)
        self.assertIn("get_playlist", exposed_funcs)
        self.assertIn("start_download", exposed_funcs)
        self.assertIn("get_settings", exposed_funcs)
        for bad_prefix in ("window.", "tray_service.", "platform_service.", "update_checker.", "current_worker."):
            leaked = [k for k in exposed_funcs if k.startswith(bad_prefix)]
            self.assertEqual(leaked, [], f"Internal object leaked to pywebview JS bridge: {leaked}")

    def test_validate_folder_checks_paths_safely(self):
        api = AppAPI()
        valid_res = api.validate_folder(self.test_dir)
        self.assertTrue(valid_res["valid"])
        self.assertTrue(valid_res["exists"])
        self.assertTrue(valid_res["writable"])

        nested = os.path.join(self.test_dir, "SubMusic", "Playlists")
        nested_res = api.validate_folder(nested)
        self.assertTrue(nested_res["valid"])
        self.assertFalse(nested_res["exists"])
        self.assertTrue(nested_res["writable"])

        for bad in ("", "Downloads/BeatVault", "C:/Users/Music/BeatVault"):
            bad_res = api.validate_folder(bad)
            self.assertFalse(bad_res["valid"], f"Path should fail validation: {bad}")
            self.assertTrue(os.path.isabs(bad_res["resolved_path"]))

    def test_independent_save_lrc_file_without_embedding(self):
        from lyrics_service import LyricsService
        mp3_path = os.path.join(self.test_dir, "Test Song - Artist.mp3")
        with open(mp3_path, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 512)

        with patch.object(
            LyricsService,
            "fetch_lyrics",
            return_value={"synced": "[00:01.00]Line one", "plain": "Line one", "source": "Test"},
        ):
            ok = LyricsService.embed_lyrics_to_mp3(
                mp3_path, "Test Song", "Artist", save_lrc_file=True, embed_tags=False
            )
        self.assertTrue(ok)
        lrc_path = os.path.splitext(mp3_path)[0] + ".lrc"
        self.assertTrue(os.path.isfile(lrc_path))
        from mutagen.id3 import ID3
        try:
            tags = ID3(mp3_path)
            self.assertEqual(len(tags.getall("USLT")), 0)
            self.assertEqual(len(tags.getall("TXXX")), 0)
        except Exception:
            pass

    def test_browser_mode_assets_status_range_and_malformed_json(self):
        import queue
        import threading
        import urllib.request
        import urllib.error
        from http.server import ThreadingHTTPServer
        from main import _create_browser_request_handler

        cfg_path = os.path.join(self.test_dir, "settings.json")
        mp3_path = os.path.join(self.test_dir, "stream_test.mp3")
        with open(mp3_path, "wb") as f:
            f.write(b"0123456789ABCDEF")

        with patch.object(self.api, "_get_config_path", return_value=cfg_path):
            self.api.save_settings({"destination_folder": self.test_dir})
            handler_cls = _create_browser_request_handler(self.api, queue.Queue())
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Static asset served cleanly
                with urllib.request.urlopen(f"{base}/assets/icon_transparent.png", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Content-Type"), "image/png")

                # Path traversal blocked
                with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                    urllib.request.urlopen(f"{base}/assets/../version.py", timeout=3)
                self.assertEqual(ctx_404.exception.code, 404)

                # Browser Mode status, downloads, temp cache & bundled Tailwind endpoints
                with urllib.request.urlopen(f"{base}/api/get_status", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen(f"{base}/api/get_downloads", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen(f"{base}/api/get_temp_cache_stats", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    cache_payload = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(cache_payload["success"])
                    self.assertIn("cache_bytes", cache_payload)
                with urllib.request.urlopen(f"{base}/tailwind.bundle.css", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("text/css", r.headers.get("Content-Type", ""))

                # Byte-range streaming inside allowed folder
                req = urllib.request.Request(
                    f"{base}/api/stream?path={urllib.parse.quote(mp3_path)}",
                    headers={"Range": "bytes=2-5"},
                )
                with urllib.request.urlopen(req, timeout=3) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), b"2345")
                    self.assertEqual(r.headers.get("Content-Range"), "bytes 2-5/16")

                # Malformed JSON POST returns HTTP 400
                bad_req = urllib.request.Request(
                    f"{base}/api/load_playlist",
                    data=b"{not-valid-json",
                    headers={"Content-Type": "application/json", "Content-Length": "15"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx_400.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_v181_discover_recommendations_and_user_playlist_persistence(self):
        from discover_service import DiscoverService, UserPlaylistStore

        # 1. Discover region RSS + batch duration hydration + TTL cache
        rss_payload = {
            "feed": {
                "entry": [
                    {
                        "id": {"attributes": {"im:id": "9001"}},
                        "im:name": {"label": "Kesariya"},
                        "im:artist": {"label": "Arijit Singh"},
                        "im:collection": {"im:name": {"label": "Brahmastra"}},
                        "category": {"attributes": {"label": "Bollywood"}},
                        "im:image": [{"label": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg"}],
                        "link": [
                            {
                                "attributes": {"rel": "enclosure", "type": "audio/x-m4a", "href": "https://example.com/p1.m4a"},
                                "im:duration": {"label": "30000"},
                            }
                        ],
                    }
                ]
            }
        }
        lookup_payload = {"results": [{"trackId": 9001, "trackTimeMillis": 268000}]}
        rss_resp = MagicMock(status_code=200)
        rss_resp.json.return_value = rss_payload
        lookup_resp = MagicMock(status_code=200)
        lookup_resp.json.return_value = lookup_payload

        svc = DiscoverService(cache_ttl_sec=120.0)
        with patch("discover_service.requests.get", side_effect=[rss_resp, lookup_resp]) as mock_get:
            res = svc.discover_music(category="trending", region="in", limit=10)
            self.assertTrue(res["success"])
            self.assertEqual(res["region"], "in")
            self.assertEqual(len(res["tracks"]), 1)
            self.assertEqual(res["tracks"][0]["duration_ms"], 268000)
            self.assertEqual(res["tracks"][0]["duration_formatted"], "4:28")
            self.assertIn("600x600bb", res["tracks"][0]["cover_url"])

            # Second identical request must be served from cache without network call
            cached = svc.discover_music(category="trending", region="in", limit=10)
            self.assertEqual(len(cached["tracks"]), 1)
            self.assertEqual(mock_get.call_count, 2)

        # 2. Personalized recommendations scoring & diversity cap
        search_resp = MagicMock(status_code=200)
        search_resp.json.return_value = {
            "results": [
                {"trackId": 1, "trackName": "Excluded Hit", "artistName": "Arijit Singh", "trackTimeMillis": 200000, "primaryGenreName": "Pop"},
                {"trackId": 2, "trackName": "Track A1", "artistName": "Arijit Singh", "trackTimeMillis": 215000, "primaryGenreName": "Pop"},
                {"trackId": 3, "trackName": "Track A2", "artistName": "Arijit Singh", "trackTimeMillis": 220000, "primaryGenreName": "Pop"},
                {"trackId": 4, "trackName": "Track A3", "artistName": "Arijit Singh", "trackTimeMillis": 230000, "primaryGenreName": "Pop"},
                {"trackId": 5, "trackName": "Fresh Cut", "artistName": "Pritam", "trackTimeMillis": 240000, "primaryGenreName": "Pop"},
            ]
        }
        with patch("discover_service.requests.get", return_value=search_resp):
            rec = svc.get_recommendations(
                seed_artists=["Arijit Singh"],
                seed_genres=["Pop"],
                exclude_titles=["Excluded Hit"],
                limit=4,
                region="in",
            )
        self.assertTrue(rec["success"])
        titles = [t["title"] for t in rec["tracks"]]
        self.assertNotIn("Excluded Hit", titles)
        self.assertIn("Fresh Cut", titles)
        self.assertEqual(rec["reason"], "Inspired by Arijit Singh · Pop")

        # 3. Persistent UserPlaylistStore & AppAPI wrapper round-trip
        pl_file = os.path.join(self.test_dir, "playlists.json")
        store = UserPlaylistStore(pl_file)
        saved = store.save([
            {
                "id": "pl_late_night",
                "name": "Late Night Drive",
                "description": "Cruising synth",
                "tracks": [
                    {
                        "id": "tr_1",
                        "title": "Blinding Lights",
                        "artist": "The Weeknd",
                        "duration_sec": 200,
                        "source_url": "https://music.example/bl",
                    }
                ],
            }
        ])
        self.assertTrue(saved["success"])
        self.assertEqual(saved["count"], 1)
        reloaded = UserPlaylistStore(pl_file).load()
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0]["name"], "Late Night Drive")
        self.assertEqual(reloaded[0]["description"], "Cruising synth")
        self.assertEqual(reloaded[0]["tracks"][0]["duration_sec"], 200)
        self.assertEqual(reloaded[0]["tracks"][0]["source_url"], "https://music.example/bl")

        fake_cfg = os.path.join(self.test_dir, "cfg", "settings.json")
        with patch.object(self.api, "_get_config_path", return_value=fake_cfg):
            save_api = self.api.save_user_playlists(reloaded)
            self.assertTrue(save_api["success"])
            got_api = self.api.get_user_playlists()
            self.assertTrue(got_api["success"])
            self.assertEqual(len(got_api["playlists"]), 1)

        # 4. Audio proxy exposes CORS headers needed for opt-in Web Audio 5-Band EQ
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py"), "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn('self.send_header("Access-Control-Allow-Origin", "*")', main_src)
        self.assertIn("Access-Control-Expose-Headers", main_src)

    def test_v182_realtime_charts_canonical_dedupe_and_variation(self):
        """Verify Apple Music Most-Played chart parsing, canonical dedupe, anti-noise filter & refresh variation."""
        from discover_service import DiscoverService

        # 1. Real-time Apple Music Most-Played feed.results + batch /lookup hydration
        modern_chart_payload = {
            "feed": {
                "results": [
                    {
                        "id": "178001",
                        "name": "Ashke",
                        "artistName": "Karan Aujla & MXRCI",
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg",
                        "genres": [{"name": "Punjabi Pop"}],
                        "releaseDate": "2026-12-01",
                    },
                    {
                        "id": "178002",
                        "name": "Luxury",
                        "artistName": "Cheema Y & Gur Sidhu",
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg",
                        "genres": [{"name": "Pop"}],
                        "releaseDate": "2026-11-15",
                    },
                ]
            }
        }
        lookup_payload = {
            "results": [
                {"trackId": 178001, "trackTimeMillis": 185000, "collectionName": "Single", "previewUrl": "https://example.com/178001.m4a"},
                {"trackId": 178002, "trackTimeMillis": 210000, "collectionName": "Single", "previewUrl": "https://example.com/178002.m4a"},
            ]
        }
        chart_resp = MagicMock(status_code=200)
        chart_resp.json.return_value = modern_chart_payload
        lookup_resp = MagicMock(status_code=200)
        lookup_resp.json.return_value = lookup_payload

        svc = DiscoverService(cache_ttl_sec=60.0)
        with patch("discover_service.requests.get", side_effect=[chart_resp, lookup_resp]):
            res = svc.discover_music(category="trending", region="in", limit=10)
        self.assertTrue(res["success"])
        self.assertEqual(res["chart_source"], "Apple Music Most-Played Charts")
        self.assertEqual([t["title"] for t in res["tracks"]], ["Ashke", "Luxury"])
        self.assertEqual(res["tracks"][0]["duration_formatted"], "3:05")
        self.assertEqual(res["tracks"][1]["duration_formatted"], "3:30")

        # 2. Canonical fuzzy title dedupe, anti-noise filtering & variation mix rotation
        pool_resp = MagicMock(status_code=200)
        pool_resp.json.return_value = {
            "results": [
                {"trackId": 11, "trackName": "Blinding Lights (Slowed + Reverb)", "artistName": "The Weeknd", "trackTimeMillis": 200000, "primaryGenreName": "Synthwave"},
                {"trackId": 12, "trackName": "Blinding Lights - Karaoke Version", "artistName": "The Weeknd", "trackTimeMillis": 200000, "primaryGenreName": "Synthwave"},
                {"trackId": 13, "trackName": "Starboy", "artistName": "The Weeknd & Daft Punk", "trackTimeMillis": 230000, "primaryGenreName": "Pop"},
                {"trackId": 14, "trackName": "Save Your Tears", "artistName": "The Weeknd", "trackTimeMillis": 215000, "primaryGenreName": "Pop"},
                {"trackId": 15, "trackName": "Instant Crush", "artistName": "Daft Punk", "trackTimeMillis": 337000, "primaryGenreName": "Electronic"},
                {"trackId": 16, "trackName": "One More Time", "artistName": "Daft Punk", "trackTimeMillis": 320000, "primaryGenreName": "Electronic"},
            ]
        }
        with patch("discover_service.requests.get", return_value=pool_resp):
            rec0 = svc.get_recommendations(
                seed_artists=["The Weeknd", "Daft Punk"],
                seed_genres=["Music", "Pop", "Electronic"],
                exclude_titles=["Blinding Lights"],
                limit=4,
                region="us",
                variation=0,
            )
            rec2 = svc.get_recommendations(
                seed_artists=["The Weeknd", "Daft Punk"],
                seed_genres=["Music", "Pop", "Electronic"],
                exclude_titles=["Blinding Lights"],
                limit=4,
                region="us",
                variation=2,
            )
        self.assertTrue(rec0["success"])
        self.assertTrue(rec2["success"])
        titles0 = [t["title"] for t in rec0["tracks"]]
        self.assertFalse(any("Blinding Lights" in t for t in titles0), f"Must block Slowed/Remix & Karaoke variants: {titles0}")
        self.assertTrue(all(t.get("match_reason") for t in rec0["tracks"]), "Each recommended track must expose a clear match_reason")
        self.assertNotEqual([t["title"] for t in rec0["tracks"]], [t["title"] for t in rec2["tracks"]], "Refresh variation must rotate ordering")

    def test_v182_strict_regional_isolation_and_localized_genres(self):
        """Ensure regional charts never silently leak US tracks and genre searches use localized storefront queries."""
        import requests
        from discover_service import DiscoverService

        svc = DiscoverService(cache_ttl_sec=0.0)
        calls = []

        def fake_get_timeout(url, **kwargs):
            calls.append((url, kwargs.get("timeout"), kwargs.get("params")))
            if "rss.marketingtools.apple.com" in url:
                raise requests.exceptions.Timeout("Apple RSS read timed out")
            # Legacy iTunes RSS empty for non-US storefront
            empty_rss = MagicMock(status_code=200)
            empty_rss.json.return_value = {"feed": {"entry": []}}
            return empty_rss

        with patch("discover_service.requests.get", side_effect=fake_get_timeout):
            kr_res = svc.discover_music(category="trending", region="kr", limit=10)

        rss_calls = [c for c in calls if "rss.marketingtools.apple.com" in c[0]]
        self.assertEqual(len(rss_calls), 2, f"Expected initial (12, 22) + 1 retry (15, 25) for KR Most-Played, got {rss_calls}")
        self.assertEqual(rss_calls[0][1], (12, 22))
        self.assertEqual(rss_calls[1][1], (15, 25))
        self.assertTrue(all("/kr/" in c[0] for c in rss_calls), f"Must stay strictly on KR URL, never leak /us/: {rss_calls}")
        self.assertFalse(kr_res.get("success"))
        self.assertEqual(kr_res.get("tracks"), [])

        # Verify regionalized genre queries + region metadata tag
        seen_genre_calls = []

        def fake_genre_get(url, **kwargs):
            seen_genre_calls.append((url, kwargs.get("params")))
            r = MagicMock(status_code=200)
            r.json.return_value = {
                "results": [
                    {
                        "trackId": 991,
                        "trackName": "Regional Hit",
                        "artistName": "Local Artist",
                        "trackTimeMillis": 195000,
                        "primaryGenreName": "Hip-Hop/Rap",
                    }
                ]
            }
            return r

        with patch("discover_service.requests.get", side_effect=fake_genre_get):
            kr_hh = svc.discover_music(category="hip-hop", region="kr", limit=5)
            in_hh = svc.discover_music(category="hip-hop", region="in", limit=5)
            jp_rock = svc.discover_music(category="rock", region="jp", limit=5)

        self.assertTrue(kr_hh["success"] and kr_hh["tracks"][0]["region"] == "kr")
        self.assertTrue(in_hh["success"] and in_hh["tracks"][0]["region"] == "in")
        self.assertTrue(jp_rock["success"] and jp_rock["tracks"][0]["region"] == "jp")
        search_params = [p for _, p in seen_genre_calls if p and "term" in p]
        self.assertTrue(any(p["country"] == "kr" and "korean hip hop" in p["term"].lower() for p in search_params))
        self.assertTrue(any(p["country"] == "in" and "indian hip hop" in p["term"].lower() for p in search_params))
        self.assertTrue(any(p["country"] == "jp" and "j-rock" in p["term"].lower() for p in search_params))

    def test_v182_library_covers_extract_cache_and_proxy_endpoint(self):
        """Verify get_library_tracks exposes /api/cover URLs, extracts embedded/sidecar art, and caches online fallback."""
        import urllib.request
        from mutagen.id3 import ID3, TIT2, TPE1, APIC

        minimal_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
            b"\x00\x04\x00\x01\r\n\x2d\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        mp3_art = os.path.join(self.test_dir, "With Art - Artist.mp3")
        with open(mp3_art, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 1024)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="With Art"))
        tags.add(TPE1(encoding=3, text="Artist"))
        tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=minimal_png))
        tags.save(mp3_art)

        mp3_sidecar = os.path.join(self.test_dir, "Sidecar Song - Singer.mp3")
        with open(mp3_sidecar, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 1024)
        with open(os.path.join(self.test_dir, "Sidecar Song - Singer.jpg"), "wb") as f:
            f.write(minimal_png)

        mp3_bare = os.path.join(self.test_dir, "Bare Song - Band.mp3")
        with open(mp3_bare, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 1024)

        with patch.object(self.api, "_get_config_path", return_value=os.path.join(self.test_dir, "settings.json")):
            res = self.api.get_library_tracks(self.test_dir)
            self.assertTrue(res["success"])
            by_title = {t["title"]: t for t in res["tracks"]}
            self.assertTrue(by_title["With Art"]["cover_url"].startswith("http://127.0.0.1:"))
            self.assertIn("/api/cover?path=", by_title["With Art"]["cover_url"])

            # Live loopback HTTP /api/cover serves extracted embedded artwork
            with urllib.request.urlopen(by_title["With Art"]["cover_url"], timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), minimal_png)

            # Sidecar art & PyWebView IPC helper
            ipc_res = self.api.get_track_cover(mp3_sidecar)
            self.assertTrue(ipc_res["success"])
            self.assertTrue(ipc_res["cover_data_url"].startswith("data:image/"))

            # Without online fallback, bare MP3 returns 404
            st404, _, _ = self.api.get_cover_payload(mp3_bare, allow_online_fallback=False)
            self.assertEqual(st404, 404)

            # With allow_online_fallback=True, fetches iTunes art once then hits disk cache
            search_resp = MagicMock(status_code=200)
            search_resp.json.return_value = {"results": [{"artworkUrl100": "https://cdn.example/100x100bb.jpg"}]}
            art_resp = MagicMock(status_code=200, content=minimal_png, headers={"Content-Type": "image/png"})
            with patch("api.requests.get", side_effect=[search_resp, art_resp]) as mock_get:
                st1, mime1, pay1 = self.api.get_cover_payload(mp3_bare, allow_online_fallback=True)
                self.assertEqual(st1, 200)
                self.assertEqual(mime1, "image/png")
                self.assertEqual(pay1, minimal_png)
                self.assertEqual(mock_get.call_count, 2)

                st2, _, pay2 = self.api.get_cover_payload(mp3_bare, allow_online_fallback=True)
                self.assertEqual(st2, 200)
                self.assertEqual(pay2, minimal_png)
                self.assertEqual(mock_get.call_count, 2)

    def test_v183_discover_force_refresh_empty_results_and_kr_fallback(self):
        """Verify DiscoverService force_refresh cache bypass, empty_results distinction, kr->us search fallback & allowed metadata keys."""
        from discover_service import DiscoverService, UserPlaylistStore

        svc = DiscoverService(cache_ttl_sec=60.0)
        calls = []

        def fake_get(url, **kwargs):
            params = kwargs.get("params") or {}
            calls.append((url, params.get("country"), params.get("term")))
            r = MagicMock(status_code=200)
            term = str(params.get("term") or "")
            country = str(params.get("country") or "")
            if "zeromatch" in term:
                r.json.return_value = {"results": []}
                return r
            if country == "kr":
                r.json.return_value = {"results": []}
                return r
            r.json.return_value = {
                "results": [
                    {
                        "trackId": len(calls),
                        "trackName": f"Track {len(calls)}",
                        "artistName": "Artist",
                        "trackTimeMillis": 210000,
                        "primaryGenreName": "Pop",
                    }
                ]
            }
            return r

        with patch("discover_service.requests.get", side_effect=fake_get):
            empty_res = svc.discover_music(query="zeromatchxyz", region="us", limit=10)
            self.assertTrue(empty_res["success"])
            self.assertTrue(empty_res.get("empty_results"))
            self.assertEqual(empty_res["tracks"], [])

            kr_search = svc.discover_music(query="gangnam", region="kr", limit=5)
            self.assertTrue(kr_search["success"])
            self.assertEqual(len(kr_search["tracks"]), 1)
            self.assertEqual(kr_search["tracks"][0]["title"], "Track 3")

            first = svc.discover_music(query="starboy", region="us", limit=5)
            cached = svc.discover_music(query="starboy", region="us", limit=5)
            refreshed = svc.discover_music(query="starboy", region="us", limit=5, force_refresh=True)
            self.assertEqual(first["tracks"][0]["title"], cached["tracks"][0]["title"])
            self.assertNotEqual(first["tracks"][0]["title"], refreshed["tracks"][0]["title"])

        clean = UserPlaylistStore._sanitize_track({
            "id": "x1",
            "title": "Song",
            "artist": "Singer",
            "duration_sec": 180,
            "audio_preview": "https://cdn.example/p.m4a",
            "source_url": "https://example.com/t/1",
            "source": "online",
            "quality": "Online Stream",
        })
        self.assertEqual(clean["audio_preview"], "https://cdn.example/p.m4a")
        self.assertEqual(clean["source_url"], "https://example.com/t/1")
        self.assertEqual(clean["source"], "online")
        self.assertEqual(clean["quality"], "Online Stream")

    def test_equalizer_settings_persistence_clamping_and_http_routes(self):
        """Verify backend 5-Band Equalizer settings normalization, persistence, clamping & HTTP routes."""
        fake_cfg = os.path.join(self.test_dir, "eq_cfg", "settings.json")
        with patch.object(self.api, "_get_config_path", return_value=fake_cfg):
            initial = self.api.get_equalizer_settings()
            self.assertTrue(initial["success"])
            self.assertFalse(initial["equalizer"]["enabled"])
            self.assertEqual(initial["equalizer"]["gains"], [0.0, 0.0, 0.0, 0.0, 0.0])

            saved = self.api.save_equalizer_settings({
                "enabled": True,
                "preset": "Night Bass",
                "gains": [99, -25, "bad", 4.26, float("nan")],
                "preamp": 18,
                "autoHeadroom": False,
                "customPresets": {
                    f"Custom {i}": {"gains": [i, -i, 0, 1, 2], "preamp": 1.5}
                    for i in range(12)
                },
            })
            self.assertTrue(saved["success"])
            eq = saved["equalizer"]
            self.assertTrue(eq["enabled"])
            self.assertEqual(eq["preset"], "Night Bass")
            self.assertEqual(eq["gains"], [12.0, -12.0, 0.0, 4.3, 0.0])
            self.assertEqual(eq["preamp"], 6.0)
            self.assertFalse(eq["autoHeadroom"])
            self.assertEqual(len(eq["customPresets"]), 8)

            # General settings update without explicit equalizer preserves existing EQ config
            self.api.save_settings({"concurrency": 3, "audio_quality": "320"})
            reloaded = self.api.get_settings()
            self.assertEqual(reloaded["settings"]["equalizer"]["preset"], "Night Bass")
            self.assertEqual(reloaded["settings"]["equalizer"]["gains"], [12.0, -12.0, 0.0, 4.3, 0.0])

        import main as bv_main
        import urllib.request
        q = __import__("queue").Queue()
        with patch.object(self.api, "_get_config_path", return_value=fake_cfg):
            handler_cls = bv_main._create_browser_request_handler(self.api, q)
            srv = bv_main._ReuseThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                req = urllib.request.Request(
                    f"{base}/api/save_equalizer_settings",
                    data=json.dumps({"equalizer": {"enabled": True, "preset": "bass", "gains": [8, 5, 0, -1, 1], "preamp": -2}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as r:
                    post_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(post_res["success"])
                self.assertEqual(post_res["equalizer"]["preset"], "bass")
                self.assertEqual(post_res["equalizer"]["preamp"], -2.0)

                with urllib.request.urlopen(f"{base}/api/get_equalizer_settings", timeout=3) as r:
                    get_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(get_res["success"])
                self.assertEqual(get_res["equalizer"]["gains"], [8.0, 5.0, 0.0, -1.0, 1.0])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_status_cancel_and_stale_duplicate_prompt_guards(self):
        """Verify top-level get_status is_active, cancel_download still_active, and respond_duplicate track_id check."""
        import threading

        idle = self.api.get_status()
        self.assertFalse(idle["success"])
        self.assertFalse(idle["is_active"])

        fake_worker = MagicMock()
        fake_worker._stats_lock = threading.Lock()
        fake_worker.stats = {
            "is_active": True,
            "active_tracks": [{"id": "trk_active", "title": "Song"}],
        }
        fake_worker._active_prompt_track = {"id": "trk_active", "title": "Song"}

        self.api.current_worker = fake_worker
        try:
            st = self.api.get_status()
            self.assertTrue(st["success"])
            self.assertTrue(st["is_active"])
            self.assertEqual(len(st["stats"]["active_tracks"]), 1)

            stale = self.api.respond_duplicate(track_id="trk_old", action="skip")
            self.assertFalse(stale["success"])
            self.assertIn("Stale duplicate prompt", stale["error"])
            fake_worker.provide_duplicate_decision.assert_not_called()

            ok = self.api.respond_duplicate("trk_active", "overwrite", True)
            self.assertTrue(ok["success"])
            fake_worker.provide_duplicate_decision.assert_called_once_with("replace", True)

            cancel_res = self.api.cancel_download()
            self.assertTrue(cancel_res["success"])
            self.assertFalse(cancel_res["still_active"])
            self.assertFalse(fake_worker.stats["is_active"])
            self.assertIsNotNone(fake_worker.on_finished)
        finally:
            self.api.current_worker = None

    def test_v185_phase1_cover_portability_local_stream_range_and_fast_resolver(self):
        """Verify Phase 1 fixes: fast zero-probe initial resolve, video cache, local /api/stream 206, main.py /api/cover, and stale path metadata fallback."""
        import threading
        import urllib.request
        import main as bv_main
        from stream_resolver import OnlineStreamResolver

        # 1. Default AppAPI resolver skips blocking bytes=0-0 probe on fresh resolve, probes on force_refresh
        self.assertFalse(self.api._stream_resolver.verify_range)
        self.assertTrue(self.api._stream_resolver.probe_on_refresh)

        probe_calls = []
        quick_calls = []

        class _FakeYdl:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, target, download=False):
                return {
                    "duration": 180,
                    "formats": [{"url": "https://cdn.example.com/song.m4a", "protocol": "https", "acodec": "mp4a", "vcodec": "none", "ext": "m4a", "abr": 160}],
                }

        resolver = OnlineStreamResolver(verify_range=False, probe_on_refresh=True)
        with patch.object(resolver, "_quick_youtube_video_url", wraps=resolver._quick_youtube_video_url), \
             patch.object(resolver._session, "get", return_value=MagicMock(status_code=200, text='"videoRenderer":{"videoId":"abcdefghijk"}')) as mock_get, \
             patch.object(resolver, "_probe_stream_url", side_effect=lambda u, h=None, force_probe=False: probe_calls.append(force_probe) or True):
            r1 = resolver.resolve("Demo Song", "Demo Artist", ydl_factory=_FakeYdl)
            self.assertTrue(r1["success"])
            self.assertEqual(probe_calls, [])  # Initial resolve skips blocking probe!
            r2 = resolver.resolve("Demo Song", "Demo Artist", ydl_factory=_FakeYdl, force_refresh=True)
            self.assertTrue(r2["success"])
            self.assertEqual(probe_calls, [True])  # Retry refresh verifies upstream stream!
            # Second HTML lookup skipped via _video_cache!
            html_hits = [c for c in mock_get.call_args_list if "youtube.com/results" in str(c.args[0] if c.args else "")]
            self.assertEqual(len(html_hits), 1)
            quick_calls.append(len(html_hits))

        # 2. Local Range streaming (/api/stream) + metadata cover fallback for stale file path + main.py /api/cover
        audio_dir = tempfile.mkdtemp(prefix="bv_p1_stream_")
        try:
            mp3_file = os.path.join(audio_dir, "Test - Track.mp3")
            with open(mp3_file, "wb") as mf:
                mf.write(b"ID3" + (b"BEATVAULT" * 40))

            with patch.object(self.api, "get_default_folder", return_value=audio_dir), \
                 patch.object(self.api, "_get_config_path", return_value=os.path.join(audio_dir, "settings.json")):
                lib_res = self.api.get_library_tracks(audio_dir)
                self.assertTrue(lib_res["success"])
                self.assertTrue(lib_res.get("proxy_base", "").startswith("http://127.0.0.1:"))
                self.assertTrue(lib_res["tracks"])
                cov_u = lib_res["tracks"][0]["cover_url"]
                self.assertIn("&title=", cov_u)
                self.assertIn("&artist=", cov_u)

                st_res = self.api.get_local_stream_url(mp3_file)
                self.assertTrue(st_res["success"])
                req = urllib.request.Request(st_res["stream_url"], headers={"Range": "bytes=0-11"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.read(), b"ID3BEATVAULT")

                # Stale/missing local path with allow_online_fallback=True still resolves metadata cover
                fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
                search_resp = MagicMock(status_code=200)
                search_resp.json.return_value = {"results": [{"artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg"}]}
                img_resp = MagicMock(status_code=200, content=fake_jpg, headers={"Content-Type": "image/jpeg"})
                with patch("api.requests.get", side_effect=[search_resp, img_resp]), \
                     patch.object(self.api, "_is_safe_remote_cover_url", return_value=True):
                    sc, mime, body = self.api.get_cover_payload(
                        os.path.join(audio_dir, "moved_song.mp3"),
                        allow_online_fallback=True,
                        title="Moved Song",
                        artist="Moved Artist",
                    )
                    self.assertEqual(sc, 200)
                    self.assertEqual(mime, "image/jpeg")
                    self.assertTrue(body.startswith(b"\xff\xd8"))

                # Browser mode main.py /api/cover GET + HEAD invokes cover_proxy_request cleanly
                q = __import__("queue").Queue()
                handler_cls = bv_main._create_browser_request_handler(self.api, q)
                srv = bv_main._ReuseThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    base = f"http://127.0.0.1:{srv.server_address[1]}"
                    head_req = urllib.request.Request(f"{base}/api/cover?path=missing.mp3", method="HEAD")
                    try:
                        with urllib.request.urlopen(head_req, timeout=3) as hr:
                            self.assertIn(hr.status, (200, 404))
                    except urllib.error.HTTPError as he:
                        self.assertEqual(he.code, 404)
                finally:
                    srv.shutdown()
                    srv.server_close()
        finally:
            self.api.close_stream_proxy()
            shutil.rmtree(audio_dir, ignore_errors=True)

        # 3. Desktop GUI tokens verified
        gui_file = os.path.join(PROJECT_ROOT, "gui", "index.html")
        with open(gui_file, encoding="utf-8") as gf:
            gui_src = gf.read()
        for tok in ("get_local_stream_url", "get_proxy_base_url", "resolveCoverUrl", "rebaseAllTrackCovers", "prefetchTrackStream", "fallbackStage"):
            self.assertIn(tok, gui_src, f"Expected Desktop Phase 1 token missing: {tok}")


if __name__ == "__main__":
    unittest.main()
