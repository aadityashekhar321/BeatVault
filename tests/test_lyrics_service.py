import os
import sys
import unittest
import tempfile
import shutil
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from lyrics_service import LyricsService


class TestLyricsCleanText(unittest.TestCase):
    """Tests for LyricsService.clean_text."""

    def test_strips_parentheticals_and_tags(self):
        self.assertEqual(LyricsService.clean_text("Blinding Lights (feat. Drake)"), "Blinding Lights")
        self.assertEqual(LyricsService.clean_text("Starboy [Official Audio]"), "Starboy")
        self.assertEqual(LyricsService.clean_text("Song Title {Remastered 2020}"), "Song Title")

    def test_preserves_clean_text(self):
        self.assertEqual(LyricsService.clean_text("Bohemian Rhapsody"), "Bohemian Rhapsody")

    def test_handles_empty_or_none(self):
        self.assertEqual(LyricsService.clean_text(""), "")
        self.assertEqual(LyricsService.clean_text(None), "")


class TestLrcTimecodeParser(unittest.TestCase):
    """Tests for LyricsService.parse_timecode and parse_lrc."""

    def test_parse_timecode_two_digit_ms(self):
        self.assertEqual(LyricsService.parse_timecode("[01:23.45]"), 83.45)
        self.assertEqual(LyricsService.parse_timecode("01:23.45"), 83.45)

    def test_parse_timecode_three_digit_ms(self):
        self.assertEqual(LyricsService.parse_timecode("[00:05.500]"), 5.5)
        self.assertEqual(LyricsService.parse_timecode("[02:10.050]"), 130.05)

    def test_parse_timecode_zero_and_start(self):
        self.assertEqual(LyricsService.parse_timecode("[00:00.00]"), 0.0)

    def test_parse_timecode_one_and_three_digit_minutes(self):
        self.assertEqual(LyricsService.parse_timecode("[1:23.45]"), 83.45)
        self.assertEqual(LyricsService.parse_timecode("[105:02.500]"), 6302.5)

    def test_parse_timecode_invalid_format(self):
        self.assertIsNone(LyricsService.parse_timecode("invalid"))
        self.assertIsNone(LyricsService.parse_timecode(""))
        self.assertIsNone(LyricsService.parse_timecode(None))

    def test_parse_lrc_full_structured_output(self):
        lrc_content = """
        [ti:Blinding Lights]
        [ar:The Weeknd]
        [al:After Hours]
        [00:05.20]Yeah
        [00:15.80]I've been on my own for long enough
        [00:22.45]Maybe you can show me how to love
        """
        parsed = LyricsService.parse_lrc(lrc_content)
        self.assertEqual(len(parsed), 3)

        self.assertEqual(parsed[0]["time"], 5.20)
        self.assertEqual(parsed[0]["text"], "Yeah")

        self.assertEqual(parsed[1]["time"], 15.80)
        self.assertEqual(parsed[1]["text"], "I've been on my own for long enough")

        self.assertEqual(parsed[2]["time"], 22.45)
        self.assertEqual(parsed[2]["text"], "Maybe you can show me how to love")

    def test_parse_lrc_multiple_timestamps_single_line(self):
        lrc_content = "[00:10.50][00:20.50]Repeated chorus verse"
        parsed = LyricsService.parse_lrc(lrc_content)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["time"], 10.50)
        self.assertEqual(parsed[0]["text"], "Repeated chorus verse")
        self.assertEqual(parsed[1]["time"], 20.50)
        self.assertEqual(parsed[1]["text"], "Repeated chorus verse")

    def test_parse_lrc_sorts_out_of_order_lines(self):
        lrc_content = """
        [00:30.00]Line three
        [00:10.00]Line one
        [00:20.00]Line two
        """
        parsed = LyricsService.parse_lrc(lrc_content)
        times = [entry["time"] for entry in parsed]
        self.assertEqual(times, [10.0, 20.0, 30.0])

    def test_parse_lrc_empty_or_no_tags(self):
        self.assertEqual(LyricsService.parse_lrc(""), [])
        self.assertEqual(LyricsService.parse_lrc("Just plain lyrics without tags\nSecond line"), [])
        self.assertEqual(LyricsService.parse_lrc(None), [])

    def test_parse_lrc_single_and_three_digit_minutes(self):
        lrc_content = "[1:23.45]Short minute line\n[100:05.50]Long track line"
        parsed = LyricsService.parse_lrc(lrc_content)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0], {"time": 83.45, "text": "Short minute line"})
        self.assertEqual(parsed[1], {"time": 6005.5, "text": "Long track line"})


class TestFetchLyrics(unittest.TestCase):
    """Tests for LyricsService.fetch_lyrics API calls with requests mocking."""

    @patch("requests.get")
    def test_fetch_lyrics_direct_get_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "plainLyrics": "Plain lyrics line 1\nPlain lyrics line 2",
            "syncedLyrics": "[00:05.00]Line 1\n[00:10.00]Line 2"
        }
        mock_get.return_value = mock_resp

        lyrics = LyricsService.fetch_lyrics("Blinding Lights", "The Weeknd", duration_sec=200)

        self.assertIsNotNone(lyrics)
        self.assertIn("Plain lyrics line 1", lyrics["plain"])
        self.assertIn("[00:05.00]Line 1", lyrics["synced"])
        mock_get.assert_called_once()
        called_args, called_kwargs = mock_get.call_args
        self.assertIn("/get", called_args[0])
        self.assertEqual(called_kwargs["params"]["track_name"], "Blinding Lights")
        self.assertEqual(called_kwargs["params"]["duration"], 200)

    @patch("requests.get")
    def test_fetch_lyrics_search_fallback(self, mock_get):
        # 1st call to /get returns 404; 2nd call to /search returns results list
        resp_404 = MagicMock()
        resp_404.status_code = 404

        resp_search = MagicMock()
        resp_search.status_code = 200
        resp_search.json.return_value = [
            {
                "plainLyrics": "Found via search",
                "syncedLyrics": "[00:01.00]Found via search"
            }
        ]
        mock_get.side_effect = [resp_404, resp_search]

        lyrics = LyricsService.fetch_lyrics("Uncommon Track", "Indie Artist")
        self.assertIsNotNone(lyrics)
        self.assertEqual(lyrics["plain"], "Found via search")
        self.assertEqual(lyrics["synced"], "[00:01.00]Found via search")
        self.assertEqual(mock_get.call_count, 2)

    @patch("requests.get")
    def test_fetch_lyrics_both_fail_returns_none(self, mock_get):
        resp_404 = MagicMock()
        resp_404.status_code = 404
        mock_get.return_value = resp_404

        lyrics = LyricsService.fetch_lyrics("Nonexistent Song", "Nobody")
        self.assertIsNone(lyrics)

    @patch("requests.get", side_effect=Exception("Connection timed out"))
    def test_fetch_lyrics_exception_handled_gracefully(self, mock_get):
        lyrics = LyricsService.fetch_lyrics("Any Song", "Any Artist")
        self.assertIsNone(lyrics)

    @patch("requests.get")
    def test_fetch_lyrics_parses_string_and_invalid_durations_safely(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"plainLyrics": "Line", "syncedLyrics": "[0:05.00]Line"}
        mock_get.return_value = mock_resp

        LyricsService.fetch_lyrics("Song", "Artist", duration_sec="3:30")
        self.assertEqual(mock_get.call_args.kwargs["params"]["duration"], 210)

        LyricsService.fetch_lyrics("Song", "Artist", duration_sec="1:02:05")
        self.assertEqual(mock_get.call_args.kwargs["params"]["duration"], 3725)

        LyricsService.fetch_lyrics("Song", "Artist", duration_sec="215")
        self.assertEqual(mock_get.call_args.kwargs["params"]["duration"], 215)

        # Invalid duration string must not raise TypeError
        LyricsService.fetch_lyrics("Song", "Artist", duration_sec="not-a-duration")
        self.assertNotIn("duration", mock_get.call_args.kwargs["params"])

    @patch("requests.get")
    def test_fetch_lyrics_force_online_bypasses_local_lrc(self, mock_get):
        tmp_dir = tempfile.mkdtemp(prefix="beatvault_force_lrc_")
        try:
            mp3_path = os.path.join(tmp_dir, "song.mp3")
            lrc_path = os.path.join(tmp_dir, "song.lrc")
            with open(mp3_path, "wb") as f:
                f.write(b"\xff\xfb\x90\x00" + b"\x00" * 400)
            with open(lrc_path, "w", encoding="utf-8") as f:
                f.write("[1:23.45]Cached local line")

            # Offline first works
            cached = LyricsService.fetch_lyrics("Song", "Artist", file_path=mp3_path, force_online=False)
            self.assertIn("Cached local line", cached["synced"])
            mock_get.assert_not_called()

            # force_online skips local cache
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"plainLyrics": "Fresh", "syncedLyrics": "[0:02.00]Fresh online"}
            mock_get.return_value = mock_resp

            online = LyricsService.fetch_lyrics("Song", "Artist", file_path=mp3_path, force_online=True)
            self.assertEqual(online["synced"], "[0:02.00]Fresh online")
            mock_get.assert_called_once()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class TestEmbedLyricsToMp3(unittest.TestCase):
    """Tests for embedding lyrics in ID3 tags and writing .lrc sidecar files."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_lrc_")
        self.mp3_path = os.path.join(self.test_dir, "test_track.mp3")
        with open(self.mp3_path, "wb") as f:
            f.write(b"MOCK_MP3_DATA" * 50)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_nonexistent_mp3_returns_false(self):
        result = LyricsService.embed_lyrics_to_mp3(
            os.path.join(self.test_dir, "missing.mp3"),
            "Title", "Artist"
        )
        self.assertFalse(result)

    @patch.object(LyricsService, "fetch_lyrics", return_value=None)
    def test_no_lyrics_found_returns_false(self, mock_fetch):
        result = LyricsService.embed_lyrics_to_mp3(self.mp3_path, "Title", "Artist")
        self.assertFalse(result)

    @patch("lyrics_service.MP3")
    @patch.object(LyricsService, "fetch_lyrics")
    def test_embed_lyrics_and_write_lrc_file(self, mock_fetch, mock_mp3_cls):
        mock_fetch.return_value = {
            "plain": "Line 1\nLine 2",
            "synced": "[00:05.00]Line 1\n[00:10.00]Line 2"
        }

        mock_audio = MagicMock()
        mock_audio.tags = MagicMock()
        mock_mp3_cls.return_value = mock_audio

        success = LyricsService.embed_lyrics_to_mp3(
            self.mp3_path,
            title="Blinding Lights",
            artist="The Weeknd",
            save_lrc_file=True
        )

        self.assertTrue(success)
        mock_audio.save.assert_called_once_with(v2_version=3)

        # Verify .lrc file was written in the same directory
        lrc_path = os.path.join(self.test_dir, "test_track.lrc")
        self.assertTrue(os.path.exists(lrc_path))
        with open(lrc_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("[00:05.00]Line 1", content)

    @patch("lyrics_service.MP3")
    @patch.object(LyricsService, "fetch_lyrics")
    def test_embed_lyrics_without_saving_lrc_file(self, mock_fetch, mock_mp3_cls):
        mock_fetch.return_value = {
            "plain": "Plain lyrics",
            "synced": "[00:05.00]Synced lyrics"
        }
        mock_audio = MagicMock()
        mock_audio.tags = MagicMock()
        mock_mp3_cls.return_value = mock_audio

        success = LyricsService.embed_lyrics_to_mp3(
            self.mp3_path,
            title="Blinding Lights",
            artist="The Weeknd",
            save_lrc_file=False
        )

        self.assertTrue(success)
        lrc_path = os.path.join(self.test_dir, "test_track.lrc")
        self.assertFalse(os.path.exists(lrc_path))

    @patch("requests.get")
    def test_fetch_lyrics_prefers_local_sidecar_lrc_offline(self, mock_get):
        lrc_path = os.path.join(self.test_dir, "test_track.lrc")
        with open(lrc_path, "w", encoding="utf-8") as f:
            f.write("[00:02.50]Offline synced verse\n[00:06.00]Second line")

        lyrics = LyricsService.fetch_lyrics("Test Track", "Artist", file_path=self.mp3_path)
        self.assertIsNotNone(lyrics)
        self.assertIn("[00:02.50]Offline synced verse", lyrics["synced"])
        self.assertIn("Offline synced verse", lyrics["plain"])
        mock_get.assert_not_called()

    def test_load_local_lyrics_from_id3_tags(self):
        from mutagen.id3 import ID3, USLT, TXXX
        mp3_with_tags = os.path.join(self.test_dir, "tagged_track.mp3")
        with open(mp3_with_tags, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 400)
        tags = ID3()
        tags.add(USLT(encoding=3, lang="eng", desc="Lyrics", text="Plain offline verse"))
        tags.add(TXXX(encoding=3, desc="LYRICS", text="[00:01.00]Tagged synced verse"))
        tags.save(mp3_with_tags)

        local = LyricsService.load_local_lyrics(mp3_with_tags)
        self.assertIsNotNone(local)
        self.assertEqual(local["synced"], "[00:01.00]Tagged synced verse")
        self.assertEqual(local["plain"], "Plain offline verse")

    def test_load_local_lyrics_from_id3_sylt_and_short_minute_lrc(self):
        from mutagen.id3 import ID3, SYLT
        mp3_sylt = os.path.join(self.test_dir, "sylt_track.mp3")
        with open(mp3_sylt, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 400)
        tags = ID3()
        tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="Sync", text=[("First SYLT", 1500), ("Second SYLT", 83450)]))
        tags.save(mp3_sylt)

        local = LyricsService.load_local_lyrics(mp3_sylt)
        self.assertIsNotNone(local)
        self.assertIn("[00:01.50]First SYLT", local["synced"])
        self.assertIn("[01:23.45]Second SYLT", local["synced"])
        self.assertIn("First SYLT", local["plain"])

        lrc_short = os.path.join(self.test_dir, "short_min.lrc")
        mp3_short = os.path.join(self.test_dir, "short_min.mp3")
        with open(mp3_short, "wb") as f:
            f.write(b"MOCK")
        with open(lrc_short, "w", encoding="utf-8") as f:
            f.write("[1:23.45]Single digit minute line")
        local_short = LyricsService.load_local_lyrics(mp3_short)
        self.assertIsNotNone(local_short)
        self.assertEqual(local_short["synced"], "[1:23.45]Single digit minute line")
        self.assertEqual(local_short["plain"], "Single digit minute line")

    def test_offset_header_shift_ranking_and_silence_calibration(self):
        lrc_with_offset = "[offset:+500]\n[00:10.00]First line\n[00:20.00]Second line"
        parsed = LyricsService.parse_lrc(lrc_with_offset)
        self.assertEqual(parsed[0]["time"], 10.5)
        self.assertEqual(parsed[1]["time"], 20.5)

        shifted = LyricsService.shift_lrc_timestamps(lrc_with_offset, -1.5)
        self.assertNotIn("[offset:", shifted)
        self.assertEqual(LyricsService.parse_lrc(shifted)[0]["time"], 9.0)

        # Search fallback picks synced result matching target duration instead of results[0]
        resp_404 = MagicMock()
        resp_404.status_code = 404
        resp_search = MagicMock()
        resp_search.status_code = 200
        resp_search.json.return_value = [
            {"trackName": "Song (Slowed + Reverb)", "artistName": "Artist", "duration": 260, "plainLyrics": "Slowed only", "syncedLyrics": "[00:05.00]Slowed"},
            {"trackName": "Song", "artistName": "Artist", "duration": 212, "plainLyrics": "Plain", "syncedLyrics": None},
            {"trackName": "Song", "artistName": "Artist", "duration": 212, "plainLyrics": "Studio", "syncedLyrics": "[00:08.00]Exact cut"},
        ]
        with patch("requests.get", side_effect=[resp_404, resp_search]):
            res = LyricsService.fetch_lyrics("Song", "Artist", duration_sec=212)
        self.assertIsNotNone(res)
        self.assertIn("[00:08.00]Exact cut", res["synced"])

        # Calibration shifts only when extra intro silence aligns with duration gap
        cal = LyricsService._calibrate_synced_lrc("[00:05.00]Intro line", actual_duration_sec=216.0, matched_duration_sec=212.0, leading_silence_sec=3.8)
        self.assertEqual(LyricsService.parse_lrc(cal)[0]["time"], 8.8)
        untouched = LyricsService._calibrate_synced_lrc("[00:05.00]Studio line", actual_duration_sec=212.2, matched_duration_sec=212.0, leading_silence_sec=1.5)
        self.assertEqual(untouched, "[00:05.00]Studio line")

    def test_embed_writes_sylt_and_empty_desc_uslt_and_saves_offset(self):
        from mutagen.id3 import ID3
        mp3_real = os.path.join(self.test_dir, "calibrated.mp3")
        with open(mp3_real, "wb") as f:
            f.write((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 4)

        with patch.object(
            LyricsService,
            "fetch_lyrics",
            return_value={"plain": "First verse\nChorus", "synced": "[00:04.00]First verse\n[00:10.00]Chorus"},
        ):
            ok = LyricsService.embed_lyrics_to_mp3(
                mp3_real, title="Calibrated", artist="Artist", save_lrc_file=True, embed_tags=True
            )
        self.assertTrue(ok)
        tags = ID3(mp3_real)
        uslt_frames = tags.getall("USLT")
        sylt_frames = tags.getall("SYLT")
        self.assertTrue(any((getattr(f, "desc", None) == "") for f in uslt_frames))
        self.assertEqual(len(sylt_frames), 1)
        self.assertEqual(sylt_frames[0].text[0], ("First verse", 4000))

        # Saving UI offsetSec=-1.0 (user delayed display by 1s) pushes embedded tags & .lrc +1.0s
        updated = LyricsService.save_lyrics_offset(mp3_real, offset_sec=-1.0)
        self.assertIsNotNone(updated)
        self.assertIn("[00:05.00]First verse", updated)
        tags_after = ID3(mp3_real)
        self.assertEqual(tags_after.getall("SYLT")[0].text[0], ("First verse", 5000))
        with open(os.path.join(self.test_dir, "calibrated.lrc"), encoding="utf-8") as lf:
            self.assertIn("[00:05.00]First verse", lf.read())

    def test_lrclib_variant_penalty_and_raw_title_match(self):
        acoustic_cand = {
            "trackName": "Creep (Acoustic)",
            "artistName": "Radiohead",
            "albumName": "Pablo Honey",
            "duration": 238,
            "plainLyrics": "Acoustic plain",
            "syncedLyrics": "[00:05.00]When you were here before",
        }
        studio_cand = {
            "trackName": "Creep",
            "artistName": "Radiohead",
            "albumName": "Pablo Honey",
            "duration": 238,
            "plainLyrics": "Studio plain",
            "syncedLyrics": "[00:05.00]Studio line",
        }
        # Clean studio request penalizes unwanted Acoustic variant (-55.0)
        score_penalized = LyricsService._score_lrclib_candidate(
            acoustic_cand, "Creep", "Radiohead", 238, raw_title="Creep"
        )
        score_studio = LyricsService._score_lrclib_candidate(
            studio_cand, "Creep", "Radiohead", 238, raw_title="Creep"
        )
        self.assertGreater(score_studio, score_penalized + 40.0)

        # Explicitly requesting Acoustic via raw_title avoids the -55.0 penalty
        score_acoustic_req = LyricsService._score_lrclib_candidate(
            acoustic_cand, "Creep", "Radiohead", 238, raw_title="Creep (Acoustic)"
        )
        self.assertGreater(score_acoustic_req, score_penalized + 40.0)


if __name__ == "__main__":
    unittest.main()
