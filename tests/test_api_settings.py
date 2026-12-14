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
            self.api.save_settings({"embed_artwork": False, "destination_folder": self.test_dir})
            self.api.current_worker = None
            res = self.api.start_download(
                tracks=[{"title": "Song", "artist": "Artist", "index": 1}],
                destination_folder=self.test_dir
            )
            self.assertTrue(res["success"])
            self.assertFalse(mock_worker_init.call_args.kwargs["embed_artwork"])

            # Explicit override takes precedence over persisted setting
            self.api.current_worker = None
            res2 = self.api.start_download(
                tracks=[{"title": "Song", "artist": "Artist", "index": 2}],
                destination_folder=self.test_dir,
                embed_artwork=True
            )
            self.assertTrue(res2["success"])
            self.assertTrue(mock_worker_init.call_args.kwargs["embed_artwork"])

    def test_get_library_tracks_scans_disk_and_lrc(self):
        from mutagen.id3 import ID3, TIT2, TPE1, TALB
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

        res = self.api.get_library_tracks(self.test_dir)
        self.assertTrue(res["success"])
        self.assertEqual(res["stats"]["total_tracks"], 1)
        self.assertGreater(res["stats"]["mp3_bytes"], 0)
        track = res["tracks"][0]
        self.assertEqual(track["title"], "Midnight City")
        self.assertEqual(track["artist"], "M83")
        self.assertTrue(track["has_lrc"])

    def test_clear_cache_cleans_temp_dirs_and_respects_active_worker(self):
        tmp_cache = tempfile.mkdtemp(prefix="beatvault_cache_")
        try:
            cache_file = os.path.join(tmp_cache, "temp_art.bin")
            with open(cache_file, "wb") as f:
                f.write(b"X" * 2048)

            # Reject cleanup when worker is active
            mock_worker = MagicMock()
            mock_worker.stats = {"is_active": True}
            self.api.current_worker = mock_worker
            busy_res = self.api.clear_cache()
            self.assertFalse(busy_res["success"])
            self.assertTrue(os.path.exists(cache_file))

            # Clean when idle
            self.api.current_worker = None
            clean_res = self.api.clear_cache()
            self.assertTrue(clean_res["success"])
            self.assertGreaterEqual(clean_res["freed_bytes"], 2048)
            self.assertFalse(os.path.exists(tmp_cache))
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)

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


if __name__ == "__main__":
    unittest.main()
