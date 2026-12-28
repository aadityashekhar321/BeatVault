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

from duplicate_detector import DuplicateDetector


class TestSanitizeFilename(unittest.TestCase):
    """Unit tests for DuplicateDetector.sanitize_filename."""

    def test_illegal_windows_characters_removed(self):
        illegal_chars = r'AC/DC: Highway to Hell? *Live* <2020> | Special "Edition"'
        cleaned = DuplicateDetector.sanitize_filename(illegal_chars)
        for char in r'\/*?:"<>|':
            self.assertNotIn(char, cleaned)
        self.assertEqual(cleaned, "ACDC Highway to Hell Live 2020 Special Edition")

    def test_whitespace_collapsing_and_stripping(self):
        messy = "   Queen   -   Bohemian   Rhapsody   "
        self.assertEqual(DuplicateDetector.sanitize_filename(messy), "Queen - Bohemian Rhapsody")

    def test_only_illegal_chars_returns_untitled(self):
        self.assertEqual(DuplicateDetector.sanitize_filename(r'\/*?:"<>|'), "untitled")

    def test_empty_or_whitespace_returns_untitled(self):
        self.assertEqual(DuplicateDetector.sanitize_filename(""), "untitled")
        self.assertEqual(DuplicateDetector.sanitize_filename("   "), "untitled")

    def test_valid_filename_preserved(self):
        name = "01. The Weeknd - Blinding Lights (2020)"
        self.assertEqual(DuplicateDetector.sanitize_filename(name), name)


class TestNormalizeText(unittest.TestCase):
    """Unit tests for DuplicateDetector.normalize_text."""

    def test_unicode_accents_decomposed(self):
        self.assertEqual(DuplicateDetector.normalize_text("Café del Mar"), "cafe del mar")
        self.assertEqual(DuplicateDetector.normalize_text("Beyoncé"), "beyonce")
        self.assertEqual(DuplicateDetector.normalize_text("Motörhead"), "motorhead")

    def test_parenthetical_tags_removed(self):
        self.assertEqual(DuplicateDetector.normalize_text("Blinding Lights (feat. Drake)"), "blinding lights")
        self.assertEqual(DuplicateDetector.normalize_text("Starboy [Official Music Video]"), "starboy")
        self.assertEqual(DuplicateDetector.normalize_text("In the End {Live in Texas}"), "in the end")

    def test_punctuation_and_special_symbols_removed(self):
        self.assertEqual(DuplicateDetector.normalize_text("Don't Stop Believin'!"), "don t stop believin")
        self.assertEqual(DuplicateDetector.normalize_text("Rock & Roll"), "rock roll")

    def test_whitespace_collapsed(self):
        self.assertEqual(DuplicateDetector.normalize_text("  hello    world  "), "hello world")

    def test_empty_or_none(self):
        self.assertEqual(DuplicateDetector.normalize_text(""), "")
        self.assertEqual(DuplicateDetector.normalize_text(None), "")


class TestSimilarityRatio(unittest.TestCase):
    """Unit tests for DuplicateDetector.similarity_ratio."""

    def test_identical_strings_equal_one(self):
        self.assertAlmostEqual(DuplicateDetector.similarity_ratio("hello", "hello"), 1.0)

    def test_minor_difference_high_ratio(self):
        ratio = DuplicateDetector.similarity_ratio("blinding lights", "blinding light")
        self.assertGreater(ratio, 0.90)

    def test_completely_different_low_ratio(self):
        ratio = DuplicateDetector.similarity_ratio("hotel california", "shape of you")
        self.assertLess(ratio, 0.35)


class TestFormatFileSize(unittest.TestCase):
    """Unit tests for DuplicateDetector.format_file_size."""

    def test_bytes_formatting(self):
        self.assertEqual(DuplicateDetector.format_file_size(500), "500 B")
        self.assertEqual(DuplicateDetector.format_file_size(0), "0 B")

    def test_kilobytes_formatting(self):
        self.assertEqual(DuplicateDetector.format_file_size(1024), "1.0 KB")
        self.assertEqual(DuplicateDetector.format_file_size(1536), "1.5 KB")

    def test_megabytes_formatting(self):
        self.assertEqual(DuplicateDetector.format_file_size(1024 * 1024), "1.00 MB")
        self.assertEqual(DuplicateDetector.format_file_size(5 * 1024 * 1024), "5.00 MB")
        self.assertEqual(DuplicateDetector.format_file_size(10485760), "10.00 MB")


class TestDuplicateDetectorFileMatching(unittest.TestCase):
    """Integration-style tests for DuplicateDetector with temporary directory and files."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_dup_")
        self.detector = DuplicateDetector(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_nonexistent_directory_handled_safely(self):
        det = DuplicateDetector(os.path.join(self.test_dir, "nonexistent_subfolder"))
        self.assertEqual(det._cache, {})
        result = det.check_duplicate("Test Song", "Test Artist")
        self.assertIsNone(result)

    def test_exact_filename_duplicate_found(self):
        file_path = os.path.join(self.test_dir, "Queen - Bohemian Rhapsody.mp3")
        with open(file_path, "wb") as f:
            f.write(b"MOCK_MP3_DATA" * 100)

        self.detector.refresh_cache()
        dup = self.detector.check_duplicate("Bohemian Rhapsody", "Queen")

        self.assertIsNotNone(dup)
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["match_type"], "filename_exact")
        self.assertEqual(dup["existing_file_name"], "Queen - Bohemian Rhapsody.mp3")
        self.assertEqual(dup["existing_file_path"], file_path)
        self.assertGreater(dup["existing_file_bytes"], 0)

    def test_fuzzy_filename_duplicate_found(self):
        file_path = os.path.join(self.test_dir, "Bohemian Rhapsody (2011 Remaster).mp3")
        with open(file_path, "wb") as f:
            f.write(b"MOCK_MP3_DATA" * 100)

        self.detector.refresh_cache()
        dup = self.detector.check_duplicate("Bohemian Rhapsody", "Queen")

        self.assertIsNotNone(dup)
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["match_type"], "filename_fuzzy")
        self.assertGreaterEqual(dup["match_confidence"], 0.83)

    def test_no_duplicate_returns_none(self):
        file_path = os.path.join(self.test_dir, "Led Zeppelin - Stairway to Heaven.mp3")
        with open(file_path, "wb") as f:
            f.write(b"MOCK_MP3_DATA" * 100)

        self.detector.refresh_cache()
        dup = self.detector.check_duplicate("Bohemian Rhapsody", "Queen")
        self.assertIsNone(dup)

    @patch("duplicate_detector.EasyID3")
    def test_id3_tag_duplicate_match(self, mock_easyid3):
        file_path = os.path.join(self.test_dir, "track01_unknown.mp3")
        with open(file_path, "wb") as f:
            f.write(b"MOCK_MP3_DATA" * 100)

        mock_instance = MagicMock()
        mock_instance.get.side_effect = lambda key, default: {
            "title": ["Blinding Lights"],
            "artist": ["The Weeknd"]
        }.get(key, default)
        mock_easyid3.return_value = mock_instance

        self.detector.refresh_cache()
        dup = self.detector.check_duplicate("Blinding Lights", "The Weeknd")

        self.assertIsNotNone(dup)
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["match_type"], "id3_tags")
        self.assertIn("Blinding Lights", dup["reason"])


class TestDestinationFilenameTemplates(unittest.TestCase):
    """Tests for naming templates and incremental filename collision handling."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="beatvault_test_tpl_")
        self.detector = DuplicateDetector(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_template_title_artist_default(self):
        full_path, name = self.detector.get_destination_filename("Yesterday", "The Beatles")
        self.assertEqual(name, "Yesterday - The Beatles.mp3")
        self.assertEqual(full_path, os.path.join(self.test_dir, name))

    def test_template_title_artist_without_artist(self):
        full_path, name = self.detector.get_destination_filename("Yesterday", "")
        self.assertEqual(name, "Yesterday.mp3")

    def test_template_artist_title(self):
        full_path, name = self.detector.get_destination_filename(
            "Yesterday", "The Beatles", template="artist_title"
        )
        self.assertEqual(name, "The Beatles - Yesterday.mp3")

    def test_template_track_title_artist(self):
        full_path, name = self.detector.get_destination_filename(
            "Yesterday", "The Beatles", track_index=1, template="track_title_artist"
        )
        self.assertEqual(name, "01. Yesterday - The Beatles.mp3")

        full_path, name = self.detector.get_destination_filename(
            "Yesterday", "The Beatles", track_index=14, template="track_title_artist"
        )
        self.assertEqual(name, "14. Yesterday - The Beatles.mp3")

    def test_template_title_only(self):
        full_path, name = self.detector.get_destination_filename(
            "Yesterday", "The Beatles", template="title_only"
        )
        self.assertEqual(name, "Yesterday.mp3")

    def test_collision_allow_copy_increments_suffix(self):
        base_name = "Yesterday - The Beatles.mp3"
        base_path = os.path.join(self.test_dir, base_name)
        with open(base_path, "wb") as f:
            f.write(b"existing")

        # First collision -> (1)
        path1, name1 = self.detector.get_destination_filename("Yesterday", "The Beatles", allow_copy=True)
        self.assertEqual(name1, "Yesterday - The Beatles (1).mp3")

        # Create that file too
        with open(path1, "wb") as f:
            f.write(b"existing 1")

        # Second collision -> (2)
        path2, name2 = self.detector.get_destination_filename("Yesterday", "The Beatles", allow_copy=True)
        self.assertEqual(name2, "Yesterday - The Beatles (2).mp3")

    def test_collision_without_allow_copy_returns_same_path(self):
        base_name = "Yesterday - The Beatles.mp3"
        base_path = os.path.join(self.test_dir, base_name)
        with open(base_path, "wb") as f:
            f.write(b"existing")

        path, name = self.detector.get_destination_filename("Yesterday", "The Beatles", allow_copy=False)
        self.assertEqual(name, base_name)
        self.assertEqual(path, base_path)

    def test_multi_artist_and_short_title_boundary_scanning(self):
        # Multi-artist collaboration match
        file1 = os.path.join(self.test_dir, "Kesariya - Pritam.mp3")
        with open(file1, "wb") as f:
            f.write(b"data")
        # Short title false-positive guard: "Tu" must not match "Tum Hi Ho"
        file2 = os.path.join(self.test_dir, "Tum Hi Ho - Arijit Singh.mp3")
        with open(file2, "wb") as f:
            f.write(b"data")
        # Non-MP3 audio format (.flac) must also be scanned
        file3 = os.path.join(self.test_dir, "Starboy - The Weeknd.flac")
        with open(file3, "wb") as f:
            f.write(b"data")

        # Auto-refresh should pick up newly added files without manual refresh_cache()
        dup1 = self.detector.check_duplicate("Kesariya", "Pritam, Arijit Singh, Amitabh Bhattacharya")
        self.assertIsNotNone(dup1)

        dup2 = self.detector.check_duplicate("Tu", "Arijit Singh")
        self.assertIsNone(dup2)

        dup3 = self.detector.check_duplicate("Starboy", "The Weeknd")
        self.assertIsNotNone(dup3)
        self.assertEqual(dup3["existing_file_name"], "Starboy - The Weeknd.flac")

    def test_gui_template_aliases(self):
        _, name_title = self.detector.get_destination_filename("Riha", "Anuv Jain", template="title")
        self.assertEqual(name_title, "Riha.mp3")
        _, name_track = self.detector.get_destination_filename("Riha", "Anuv Jain", track_index=3, template="track_title")
        self.assertEqual(name_track, "03. Riha - Anuv Jain.mp3")

    def test_empty_id3_artist_does_not_false_positive_against_different_artist(self):
        from mutagen.id3 import ID3, TIT2
        mp3_path = os.path.join(self.test_dir, "Hello - Adele.mp3")
        with open(mp3_path, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 420)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Hello"))
        tags.save(mp3_path)

        # Also a file with empty ID3 artist and no artist in filename
        opaque_path = os.path.join(self.test_dir, "track99.mp3")
        with open(opaque_path, "wb") as f:
            f.write(b"\xff\xfb\x90\x00" + b"\x00" * 420)
        tags2 = ID3()
        tags2.add(TIT2(encoding=3, text="Hello"))
        tags2.save(opaque_path)

        self.detector.refresh_cache()
        self.assertIsNone(self.detector.check_duplicate("Hello", "Lionel Richie"))
        dup_adele = self.detector.check_duplicate("Hello", "Adele")
        self.assertIsNotNone(dup_adele)
        self.assertEqual(dup_adele["existing_file_name"], "Hello - Adele.mp3")

    def test_short_title_hello_vs_hello_world_and_othello_whole_word_match(self):
        self.assertFalse(DuplicateDetector._contains_phrase("hello", "othello adele"))
        self.assertTrue(DuplicateDetector._contains_phrase("hello", "hello adele"))

        for fname in (
            "Hello World - Adele.mp3",
            "Hello World - Lionel Richie.mp3",
            "Othello - Adele.mp3",
        ):
            with open(os.path.join(self.test_dir, fname), "wb") as f:
                f.write(b"data")

        self.detector.refresh_cache()
        self.assertIsNone(self.detector.check_duplicate("Hello", "Adele"))
        self.assertIsNone(self.detector.check_duplicate("Hello", "Lionel Richie"))

    def test_incremental_cache_update_and_batch_performance(self):
        import time
        for i in range(300):
            p = os.path.join(self.test_dir, f"Track Number {i} - Artist {i}.mp3")
            with open(p, "wb") as f:
                f.write(b"x")
        self.detector.refresh_cache()

        new_file = os.path.join(self.test_dir, "Midnight City - M83.mp3")
        with open(new_file, "wb") as f:
            f.write(b"x")
        with patch.object(self.detector, "refresh_cache", wraps=self.detector.refresh_cache) as spy_refresh:
            self.detector.update_file_in_cache(new_file)
            dup = self.detector.check_duplicate("Midnight City", "M83")
            self.assertIsNotNone(dup)
            spy_refresh.assert_not_called()

        t0 = time.perf_counter()
        for i in range(300):
            self.detector.check_duplicate(f"Unmatched Song {i}", f"Other Band {i}")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0)

    def test_smart_title_variants_artist_collaborations_and_edition_protection(self):
        files = [
            "Kesariya - Arijit Singh.mp3",
            "Tum Hi Ho - Mithoon & Arijit Singh.mp3",
            "01. Apna Bana Le - From Bhediya - Sachin-Jigar.mp3",
            "Chaiyya Chaiyya - AR Rahman Official.mp3",
            "Desi Kalakaar - Yo Yo Honey Singh.mp3",
            "Sun Raha Hai - Shreya Ghoshal.mp3",
            "Dont Stop Believin - Journey.mp3",
            "Raataan Lambiyan (Slowed + Reverb) - Jubin Nautiyal.mp3",
        ]
        for fn in files:
            with open(os.path.join(self.test_dir, fn), "wb") as f:
                f.write(b"audio")

        cache_file = os.path.join(self.test_dir, "id3_meta_cache.json")
        det = DuplicateDetector(self.test_dir, meta_cache_path=cache_file)

        # Unparenthesized movie suffix + added co-artists
        self.assertIsNotNone(det.check_duplicate('Kesariya - From "Brahmastra"', "Pritam, Arijit Singh, Amitabh Bhattacharya"))
        # Pipe + feat + Official Audio noise + '&' collaborator matching
        self.assertIsNotNone(det.check_duplicate("Tum Hi Ho feat. Arijit Singh | Official Audio", "Mithoon"))
        # Multi-hyphen filename + co-artist match
        self.assertIsNotNone(det.check_duplicate("Apna Bana Le", "Sachin-Jigar, Arijit Singh"))
        # Dotted initials & YouTube channel suffix + word-subset artist addition + minor spelling diff
        self.assertIsNotNone(det.check_duplicate("Chaiyya Chaiyya", "A. R. Rahman"))
        self.assertIsNotNone(det.check_duplicate("Desi Kalakaar", "Honey Singh"))
        self.assertIsNotNone(det.check_duplicate("Sun Raha Hai", "Shreya Ghosal"))
        # Contraction folding
        self.assertIsNotNone(det.check_duplicate("Don't Stop Believin'", "Journey"))
        # Edition protection: Remix/Slowed must match same edition, NOT original!
        self.assertIsNone(det.check_duplicate("Raataan Lambiyan", "Jubin Nautiyal"))
        self.assertIsNotNone(det.check_duplicate("Raataan Lambiyan - Slowed & Reverb", "Jubin Nautiyal"))
        self.assertIsNone(det.check_duplicate("Kesariya (Slowed + Reverb)", "Arijit Singh"))
        # Word-safe 'x' artist split must never break 'Alex' or 'Sixnite' or 'Lil Nas X'
        self.assertEqual(DuplicateDetector._split_artists("DJ Anemia x Sixnite, Alex"), ["dj anemia", "sixnite", "alex"])
        self.assertEqual(DuplicateDetector._split_artists("Lil Nas X feat. Jack Harlow"), ["lil nas x", "jack harlow"])
        # Batch speed + persistent ID3 cache
        self.assertTrue(os.path.isfile(cache_file))
        with patch("duplicate_detector.EasyID3") as spy_id3:
            det2 = DuplicateDetector(self.test_dir, meta_cache_path=cache_file)
            spy_id3.assert_not_called()
            batch_res = det2.check_duplicates_batch([
                {"title": "Kesariya | Brahmastra", "artist": "Pritam, Arijit Singh"},
                {"title": "Totally Unknown Track", "artist": "Nobody"},
            ])
            self.assertIsNotNone(batch_res[0])
            self.assertIsNone(batch_res[1])

    def test_audit_part_intro_short_title_and_overwrite_guards(self):
        for fn in (
            "Unforgiven (Part 1) - Metallica.mp3",
            "(Intro) - Daft Punk.mp3",
            "Stay - Justin Bieber.mp3",
        ):
            with open(os.path.join(self.test_dir, fn), "wb") as f:
                f.write(b"audio")

        det = DuplicateDetector(self.test_dir)
        # Distinct Part numbers must NOT collide, while Pt. 1 == Part 1
        self.assertIsNone(det.check_duplicate("Unforgiven (Part 2)", "Metallica"))
        self.assertIsNotNone(det.check_duplicate("Unforgiven (Pt. 1)", "Metallica"))
        # Pure (Intro) vs (Outro) fallback must not collapse to empty string
        self.assertIsNone(det.check_duplicate("(Outro)", "Daft Punk"))
        self.assertIsNotNone(det.check_duplicate("(Intro)", "Daft Punk"))
        # Short title (<= 6 chars) must not cross-match a different artist
        self.assertIsNone(det.check_duplicate("Stay", "Rihanna"))
        self.assertIsNotNone(det.check_duplicate("Stay", "Justin Bieber"))

        # Short title filename without artist must still respect artist mismatch when caller supplies one
        bare_dir = os.path.join(self.test_dir, "bare")
        os.makedirs(bare_dir, exist_ok=True)
        with open(os.path.join(bare_dir, "Stay.mp3"), "wb") as f:
            f.write(b"audio")
        bare_det = DuplicateDetector(bare_dir)
        self.assertIsNone(bare_det.check_duplicate("Stay", "Rihanna"))
        self.assertIsNotNone(bare_det.check_duplicate("Stay", ""))

        # allow_overwrite=False forces collision suffix even when allow_copy=False
        _, out_name = det.get_destination_filename(
            "Stay",
            "Justin Bieber",
            allow_copy=False,
            allow_overwrite=False,
            existing_names={"Stay - Justin Bieber.mp3"},
        )
        self.assertEqual(out_name, "Stay - Justin Bieber (1).mp3")


if __name__ == "__main__":
    unittest.main()
