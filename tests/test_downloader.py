import os
import sys
import unittest
import tempfile
import shutil
import threading
import time
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from downloader import DownloadWorker
from duplicate_detector import DuplicateDetector


class TestDownloaderFilenameSanitizerAndTemplates(unittest.TestCase):
    """Tests for filename sanitization and template formatting within downloader flow."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_dl_tpl_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_sanitizes_illegal_windows_characters_in_track(self):
        detector = DuplicateDetector(self.test_dir)
        full_path, name = detector.get_destination_filename(
            title="Song: Live *2024*?",
            artist='AC/DC "Special" | Edition',
            template="title_artist"
        )
        for char in r'\/*?:"<>|':
            self.assertNotIn(char, name)
        self.assertIn("Song Live 2024", name)
        self.assertIn("ACDC Special Edition", name)

    def test_all_filename_templates(self):
        detector = DuplicateDetector(self.test_dir)
        title = "Blinding Lights"
        artist = "The Weeknd"

        # title_artist (default)
        _, name = detector.get_destination_filename(title, artist, template="title_artist")
        self.assertEqual(name, "Blinding Lights - The Weeknd.mp3")

        # artist_title
        _, name = detector.get_destination_filename(title, artist, template="artist_title")
        self.assertEqual(name, "The Weeknd - Blinding Lights.mp3")

        # track_title_artist
        _, name = detector.get_destination_filename(title, artist, track_index=7, template="track_title_artist")
        self.assertEqual(name, "07. Blinding Lights - The Weeknd.mp3")

        # title_only
        _, name = detector.get_destination_filename(title, artist, template="title_only")
        self.assertEqual(name, "Blinding Lights.mp3")


class TestDownloadWorkerQueue(unittest.TestCase):
    """Tests for DownloadWorker thread queue execution, state transitions, and callbacks."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_queue_")
        self.sample_tracks = [
            {
                "index": 1,
                "id": "t1",
                "title": "Song One",
                "artist": "Artist A",
                "duration_ms": 180000,
                "status": "queued",
                "status_message": "Ready",
                "progress": 0,
                "selected": True,
                "duplicate_info": None
            },
            {
                "index": 2,
                "id": "t2",
                "title": "Song Two",
                "artist": "Artist B",
                "duration_ms": 210000,
                "status": "queued",
                "status_message": "Ready",
                "progress": 0,
                "selected": True,
                "duplicate_info": None
            }
        ]

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_worker_initialization_defaults(self):
        worker = DownloadWorker(
            tracks=self.sample_tracks,
            destination_folder=self.test_dir
        )
        self.assertEqual(worker.stats["total"], 2)
        self.assertEqual(worker.stats["completed"], 0)
        self.assertEqual(worker.stats["failed"], 0)
        self.assertEqual(worker.stats["skipped"], 0)
        self.assertFalse(worker.stats["is_active"])
        self.assertFalse(worker.stats["is_paused"])
        self.assertFalse(worker.stats["is_cancelled"])

    def test_worker_pause_and_resume(self):
        worker = DownloadWorker(tracks=[], destination_folder=self.test_dir)
        self.assertTrue(worker._pause_event.is_set())

        worker.pause()
        self.assertFalse(worker._pause_event.is_set())
        self.assertTrue(worker.stats["is_paused"])

        worker.resume()
        self.assertTrue(worker._pause_event.is_set())
        self.assertFalse(worker.stats["is_paused"])

    def test_worker_cancel(self):
        worker = DownloadWorker(tracks=[], destination_folder=self.test_dir)
        self.assertFalse(worker._stop_event.is_set())

        worker.cancel()
        self.assertTrue(worker._stop_event.is_set())
        self.assertTrue(worker._pause_event.is_set())
        self.assertTrue(worker.stats["is_cancelled"])

    @patch.object(DownloadWorker, "_download_and_convert", return_value=True)
    def test_worker_processes_tracks_to_completion(self, mock_dl):
        completed_events = []
        progress_events = []
        finished_stats = []

        def on_track_complete(payload):
            completed_events.append(payload["track"]["id"])

        def on_progress(payload):
            progress_events.append(payload["percent"])

        def on_finished(stats):
            finished_stats.append(dict(stats))

        worker = DownloadWorker(
            tracks=self.sample_tracks,
            destination_folder=self.test_dir,
            max_concurrency=2,
            on_progress=on_progress,
            on_track_complete=on_track_complete,
            on_finished=on_finished
        )

        worker.run()

        self.assertEqual(worker.stats["completed"], 2)
        self.assertEqual(worker.stats["failed"], 0)
        self.assertEqual(worker.stats["skipped"], 0)
        self.assertFalse(worker.stats["is_active"])
        self.assertEqual(len(completed_events), 2)
        self.assertIn("t1", completed_events)
        self.assertIn("t2", completed_events)
        self.assertTrue(len(progress_events) > 0)
        self.assertEqual(len(finished_stats), 1)
        self.assertEqual(finished_stats[0]["completed"], 2)

    @patch.object(DownloadWorker, "_download_and_convert", return_value=False)
    def test_worker_handles_download_failures(self, mock_dl):
        worker = DownloadWorker(
            tracks=self.sample_tracks,
            destination_folder=self.test_dir
        )
        worker.run()

        self.assertEqual(worker.stats["failed"], 2)
        self.assertEqual(worker.stats["completed"], 0)
        self.assertEqual(self.sample_tracks[0]["status"], "failed")

    @patch.object(DownloadWorker, "_download_and_convert", return_value=True)
    def test_worker_duplicate_prompt_and_skip(self, mock_dl):
        # Create an existing file so duplicate is detected
        existing_file = os.path.join(self.test_dir, "Song One - Artist A.mp3")
        with open(existing_file, "wb") as f:
            f.write(b"existing")

        duplicate_reported = threading.Event()

        def on_duplicate(track, dup_info):
            # Respond to duplicate by skipping
            duplicate_reported.set()
            worker.provide_duplicate_decision("skip")

        worker = DownloadWorker(
            tracks=[self.sample_tracks[0]],
            destination_folder=self.test_dir,
            on_duplicate_detected=on_duplicate,
            auto_skip_duplicates=False
        )

        worker.run()

        self.assertTrue(duplicate_reported.is_set())
        self.assertEqual(worker.stats["duplicates"], 1)
        self.assertEqual(worker.stats["skipped"], 1)
        self.assertEqual(worker.stats["completed"], 0)
        self.assertEqual(self.sample_tracks[0]["status"], "skipped")

    @patch.object(DownloadWorker, "_download_and_convert", return_value=True)
    def test_worker_auto_skip_duplicates_skips_without_prompt(self, mock_dl):
        existing_file = os.path.join(self.test_dir, "Song One - Artist A.mp3")
        with open(existing_file, "wb") as f:
            f.write(b"existing")

        on_duplicate = MagicMock()
        worker = DownloadWorker(
            tracks=[self.sample_tracks[0]],
            destination_folder=self.test_dir,
            on_duplicate_detected=on_duplicate,
            auto_skip_duplicates=True
        )
        worker.run()

        on_duplicate.assert_not_called()
        mock_dl.assert_not_called()
        self.assertEqual(worker.stats["duplicates"], 1)
        self.assertEqual(worker.stats["skipped"], 1)
        self.assertEqual(self.sample_tracks[0]["status"], "skipped")
        self.assertEqual(self.sample_tracks[0]["progress"], 100.0)

    @patch.object(DownloadWorker, "_download_and_convert", return_value=True)
    def test_worker_duplicate_apply_to_all_download_again(self, mock_dl):
        # Create existing files for both tracks
        file1 = os.path.join(self.test_dir, "Song One - Artist A.mp3")
        file2 = os.path.join(self.test_dir, "Song Two - Artist B.mp3")
        with open(file1, "wb") as f:
            f.write(b"existing1")
        with open(file2, "wb") as f:
            f.write(b"existing2")

        prompt_counts = 0
        prompt_lock = threading.Lock()

        def on_duplicate(track, dup_info):
            nonlocal prompt_counts
            with prompt_lock:
                prompt_counts += 1
            # Apply download_again to all
            worker.provide_duplicate_decision("download_again", apply_to_all=True)

        worker = DownloadWorker(
            tracks=self.sample_tracks,
            destination_folder=self.test_dir,
            max_concurrency=1,
            on_duplicate_detected=on_duplicate,
            auto_skip_duplicates=False
        )

        worker.run()

        # Because apply_to_all is True, subsequent tracks reuse decision without re-prompting
        self.assertEqual(prompt_counts, 1)
        self.assertEqual(worker.stats["duplicates"], 2)
        self.assertEqual(worker.stats["completed"], 2)


class TestSmartDurationMatcher(unittest.TestCase):
    """Tests for DownloadWorker._smart_find_source logic."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_smart_")
        self.worker = DownloadWorker(tracks=[], destination_folder=self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_returns_direct_source_url_if_present(self):
        track = {
            "title": "Direct Song",
            "artist": "Direct Artist",
            "direct_source_url": "https://www.youtube.com/watch?v=direct123"
        }
        res = self.worker._smart_find_source(track)
        self.assertEqual(res, "https://www.youtube.com/watch?v=direct123")

    def test_short_duration_uses_fallback_query(self):
        track = {
            "title": "Short Jingle",
            "artist": "Advertiser",
            "duration_ms": 10000  # 10s < 15s
        }
        res = self.worker._smart_find_source(track)
        self.assertEqual(res, "ytsearch1:Advertiser - Short Jingle audio")

    @patch("yt_dlp.YoutubeDL")
    def test_smart_matching_picks_candidate_with_closest_duration(self, mock_ydl_cls):
        mock_ydl = MagicMock()
        # Target duration: 200s (200,000 ms)
        # Candidates: 180s (diff 20), 202s (diff 2), 250s (diff 50)
        mock_ydl.extract_info.return_value = {
            "entries": [
                {"title": "Song Title live", "duration": 200, "id": "unwanted_live"},
                {"title": "Song Title", "duration": 180, "id": "cand1"},
                {"title": "Song Title Audio", "duration": 202, "id": "cand_best", "url": "https://youtube.com/watch?v=cand_best"},
                {"title": "Song Title", "duration": 250, "id": "cand3"}
            ]
        }
        mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

        track = {
            "title": "Song Title",
            "artist": "Artist Name",
            "duration_ms": 200000
        }
        res = self.worker._smart_find_source(track)
        self.assertEqual(res, "https://youtube.com/watch?v=cand_best")

    def test_wait_if_paused_blocks_until_resumed_or_cancelled(self):
        track = {"id": "p1", "title": "Paused Track", "artist": "Artist", "progress": 42}
        events = []
        worker = DownloadWorker([track], destination_folder=self.test_dir, on_progress=lambda p: events.append(p["status"]))

        worker.pause()
        resumed_result = []

        def run_wait():
            resumed_result.append(worker._wait_if_paused(track))

        t = threading.Thread(target=run_wait, daemon=True)
        t.start()
        time.sleep(0.15)
        self.assertEqual(len(resumed_result), 0)
        self.assertEqual(track["status"], "paused")

        worker.resume()
        t.join(timeout=2)
        self.assertEqual(resumed_result, [True])
        self.assertIn("paused", events)

    def test_cancel_while_paused_unblocks_and_returns_false(self):
        track = {"id": "c1", "title": "Cancelled Track", "artist": "Artist", "progress": 30}
        worker = DownloadWorker([track], destination_folder=self.test_dir)
        worker.pause()

        results = []
        t = threading.Thread(target=lambda: results.append(worker._wait_if_paused(track)), daemon=True)
        t.start()
        time.sleep(0.1)
        worker.cancel()
        t.join(timeout=2)
        self.assertEqual(results, [False])

    def test_per_track_cancel_only_cancels_target_track(self):
        t1 = {"id": "k1", "title": "Track One", "artist": "Artist A", "index": 1}
        t2 = {"id": "k2", "title": "Track Two", "artist": "Artist B", "index": 2}
        worker = DownloadWorker([t1, t2], destination_folder=self.test_dir)
        worker.cancel_track(track_id="k1")
        self.assertTrue(worker._is_cancelled(t1))
        self.assertFalse(worker._is_cancelled(t2))

    @patch("downloader.requests.get")
    def test_embed_artwork_disabled_skips_apic_frame(self, mock_get):
        from mutagen.id3 import ID3
        mp3_path = os.path.join(self.test_dir, "no_art.mp3")
        valid_frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)  # 417-byte 128kbps 44.1kHz MPEG1 Layer3 frame
        with open(mp3_path, "wb") as f:
            f.write(valid_frame * 4)

        track = {"title": "No Cover", "artist": "Test Artist", "cover_url": "https://example.com/art.jpg"}
        worker = DownloadWorker([track], destination_folder=self.test_dir, embed_artwork=False)
        worker._embed_id3_tags(mp3_path, track)

        mock_get.assert_not_called()
        tags = ID3(mp3_path)
        self.assertEqual(tags.getall("APIC"), [])
        self.assertEqual(str(tags["TIT2"].text[0]), "No Cover")
        self.assertEqual(str(tags["TPE1"].text[0]), "Test Artist")

    def test_cancelled_and_failed_tracks_do_not_force_100_percent_progress(self):
        events = []
        worker = DownloadWorker([], destination_folder=self.test_dir, on_track_complete=events.append)

        t_fail = {"id": "f1", "title": "Fail Song", "artist": "Artist", "status": "failed", "progress": 37.5}
        worker._emit_track_complete(t_fail)
        self.assertEqual(t_fail["progress"], 37.5)
        self.assertEqual(events[-1]["percent"], 37.5)

        t_cancel = {"id": "c1", "title": "Cancel Song", "artist": "Artist", "status": "cancelled", "progress": 45.0}
        worker._emit_track_complete(t_cancel)
        self.assertEqual(t_cancel["progress"], 45.0)
        self.assertEqual(events[-1]["percent"], 45.0)

    def test_cancel_track_isolation_and_concurrent_conversion_cleanup(self):
        t_adele = {"title": "Hello", "artist": "Adele", "index": 1}
        t_lionel = {"title": "Hello", "artist": "Lionel Richie", "index": 2}
        worker = DownloadWorker([t_adele, t_lionel], destination_folder=self.test_dir)
        worker.cancel_track(title="Hello", artist="Adele")
        self.assertTrue(worker._is_cancelled(t_adele))
        self.assertFalse(worker._is_cancelled(t_lionel))

        # Cancelling unrelated track must not wake active duplicate prompt
        prompted = {"id": "p1", "title": "Prompted", "artist": "Artist"}
        worker._active_prompt_track = prompted
        worker._active_prompt_track_key = "id:p1"
        worker._duplicate_response_event.clear()
        worker.cancel_track(track_id="other-id")
        self.assertFalse(worker._duplicate_response_event.is_set())

        # Concurrent cancel finishing after conversion must delete file and mark cancelled
        out_path = os.path.join(self.test_dir, "Concurrent - Artist.mp3")
        t_conc = {"id": "cc1", "title": "Concurrent", "artist": "Artist", "index": 1}
        w2 = DownloadWorker([t_conc], destination_folder=self.test_dir)

        def fake_dl(track, target_path):
            with open(target_path, "wb") as f:
                f.write(b"audio")
            w2.cancel_track(track_id="cc1")
            return True

        with patch.object(w2, "_download_and_convert", side_effect=fake_dl):
            w2.run()

        self.assertEqual(t_conc["status"], "cancelled")
        self.assertEqual(w2.stats["cancelled"], 1)
        self.assertEqual(w2.stats["completed"], 0)
        self.assertFalse(os.path.exists(out_path))

    @patch("downloader.requests.get")
    def test_embed_id3_preserves_real_album_skips_oembed_and_converts_webp(self, mock_get):
        import io
        from PIL import Image
        from mutagen.id3 import ID3

        mp3_path = os.path.join(self.test_dir, "album_art.mp3")
        valid_frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
        with open(mp3_path, "wb") as f:
            f.write(valid_frame * 4)

        buf = io.BytesIO()
        Image.new("RGB", (16, 16), color=(10, 200, 120)).save(buf, format="WEBP")
        webp_bytes = buf.getvalue()

        img_resp = MagicMock()
        img_resp.status_code = 200
        img_resp.content = webp_bytes
        img_resp.headers = {"Content-Type": "image/webp"}
        mock_get.return_value = img_resp

        track = {
            "id": "spotify:track:abc123",
            "uri": "spotify:track:abc123",
            "title": "Blinding Lights",
            "artist": "The Weeknd",
            "album": "After Hours",
            "cover_url": "https://i.scdn.co/image/cover_no_ext",
        }
        worker = DownloadWorker([track], destination_folder=self.test_dir, playlist_title="Workout Mix", embed_artwork=True)
        worker._embed_id3_tags(mp3_path, track)

        # Must NOT call open.spotify.com/oembed when cover_url already exists
        mock_get.assert_called_once_with("https://i.scdn.co/image/cover_no_ext", timeout=10)
        tags = ID3(mp3_path)
        self.assertEqual(str(tags["TALB"].text[0]), "After Hours")
        apic_frames = tags.getall("APIC")
        self.assertEqual(len(apic_frames), 1)
        self.assertEqual(apic_frames[0].mime, "image/jpeg")

        # When track album is "Single", fall back to playlist_title (or "BeatVault")
        track_single = {
            "title": "Loose Single",
            "artist": "Artist",
            "album": "Single",
        }
        worker2 = DownloadWorker([track_single], destination_folder=self.test_dir, playlist_title="", embed_artwork=False)
        worker2._embed_id3_tags(mp3_path, track_single)
        tags2 = ID3(mp3_path)
        self.assertEqual(str(tags2["TALB"].text[0]), "BeatVault")


if __name__ == "__main__":
    unittest.main()
