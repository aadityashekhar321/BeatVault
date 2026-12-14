import os
import sys
import unittest
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from version import __version__, get_build_meta, get_version_info
    from updater import (
        parse_version,
        parse_build_marker,
        is_newer_version,
        compare_semver,
        UpdateChecker
    )
    HAS_UPDATER = True
except ImportError:
    HAS_UPDATER = False

from api import AppAPI


@unittest.skipUnless(HAS_UPDATER, "updater module not available")
class TestSemverLogic(unittest.TestCase):
    """Tests for semver string parsing and comparison in updater module."""

    def test_parse_version(self):
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("1.0.0"), (1, 0, 0))
        self.assertEqual(parse_version("v2.0.0-beta.1"), (2, 0, 0, 1))
        self.assertEqual(parse_version(""), (0, 0, 0))
        self.assertEqual(parse_version(None), (0, 0, 0))

    def test_is_newer_version(self):
        self.assertTrue(is_newer_version("1.1.0", "1.0.0"))
        self.assertTrue(is_newer_version("1.0.1", "1.0.0"))
        self.assertTrue(is_newer_version("2.0.0", "1.9.9"))
        self.assertTrue(is_newer_version("v1.2.0", "1.1.9"))

        self.assertFalse(is_newer_version("1.0.0", "1.0.0"))
        self.assertFalse(is_newer_version("0.9.0", "1.0.0"))
        self.assertFalse(is_newer_version("1.0.0", "1.0.1"))

    def test_compare_semver(self):
        self.assertEqual(compare_semver("1.2.0", "1.1.0"), 1)
        self.assertEqual(compare_semver("1.0.0", "1.0.0"), 0)
        self.assertEqual(compare_semver("1.0.0", "1.0.1"), -1)


@unittest.skipUnless(HAS_UPDATER, "updater module not available")
class TestUpdateChecker(unittest.TestCase):
    """Tests for UpdateChecker GitHub API querying and asset extraction."""

    @patch("requests.get")
    def test_update_available_detected(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "tag_name": "v2.6.0",
            "name": "BeatVault v2.6.0 Release",
            "body": "## Features\n- Better karaoke sync\n",
            "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v2.6.0",
            "assets": [
                {
                    "name": "BeatVault-Setup-v2.6.0.exe",
                    "browser_download_url": "https://github.com/releases/download/v2.6.0/installer.exe",
                    "size": 75000000
                }
            ]
        }
        mock_get.return_value = mock_resp

        checker = UpdateChecker(current_version="2.5.0")
        res = checker.check_for_updates()

        self.assertTrue(res["success"])
        self.assertTrue(res["update_available"])
        self.assertEqual(res["latest_version"], "2.6.0")
        self.assertEqual(res["download_url"], "https://github.com/releases/download/v2.6.0/installer.exe")
        self.assertEqual(len(res["assets"]), 1)
        self.assertEqual(res["assets"][0]["name"], "BeatVault-Setup-v2.6.0.exe")

    @patch("requests.get")
    def test_already_on_latest_version(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "tag_name": "v2.5.0",
            "name": "BeatVault v2.5.0",
            "body": "Latest release",
            "html_url": "https://github.com/releases/v2.5.0",
            "assets": []
        }
        mock_get.return_value = mock_resp

        checker = UpdateChecker(current_version="2.5.0")
        res = checker.check_for_updates()

        self.assertTrue(res["success"])
        self.assertFalse(res["update_available"])
        self.assertEqual(res["latest_version"], "2.5.0")

    @patch("requests.get", side_effect=Exception("Network unreachable"))
    def test_network_failure_handled_gracefully(self, mock_get):
        checker = UpdateChecker(current_version="2.5.0")
        res = checker.check_for_updates()

        self.assertFalse(res["success"])
        self.assertFalse(res["update_available"])
        self.assertEqual(res["error"], "unexpected_error")
        self.assertIn("unexpected error checking updates", res["status_message"].lower())

    @patch("requests.get")
    def test_desktop_skips_android_only_releases_in_release_list(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "tag_name": "android-v1.9.0",
                "name": "BeatVault Android android-v1.9.0",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.9.0",
                "assets": [
                    {
                        "name": "BeatVault-v1.9.0-android-debug.apk",
                        "browser_download_url": "https://github.com/releases/download/android-v1.9.0/app.apk",
                        "size": 30000000,
                    }
                ],
            },
            {
                "tag_name": "v1.8.0",
                "name": "BeatVault v1.8.0",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.8.0",
                "assets": [
                    {
                        "name": "BeatVault-Setup.exe",
                        "browser_download_url": "https://github.com/releases/download/v1.8.0/BeatVault-Setup.exe",
                        "size": 75000000,
                    }
                ],
            },
        ]
        mock_get.return_value = mock_resp

        checker = UpdateChecker(current_version="1.7.4")
        res = checker.check_for_updates()
        self.assertTrue(res["success"])
        self.assertTrue(res["update_available"])
        self.assertEqual(res["release_tag"], "v1.8.0")
        self.assertEqual(res["latest_version"], "1.8.0")
        self.assertTrue(res["download_url"].endswith("BeatVault-Setup.exe"))

    @patch("requests.get")
    def test_same_version_build_update_detection_and_marker_parsing(self, mock_get):
        parsed = parse_build_marker(
            "Notes\n<!-- bv-build:version=1.7.4;run=51;commit=abc1234;sha256=" + ("d" * 64) + " -->"
        )
        self.assertEqual(parsed["version"], "1.7.4")
        self.assertEqual(parsed["build_number"], 51)
        self.assertEqual(parsed["commit"], "abc1234")
        self.assertEqual(parsed["sha256"], "d" * 64)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "tag_name": "v1.7.4",
                "name": "BeatVault v1.7.4 (Windows Setup & Portable)",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.7.4",
                "body": "**Latest CI Build:** `v1.7.4` • Build `#51` (`abc1234`)\n<!-- bv-build:version=1.7.4;run=51;commit=abc1234;sha256=" + ("d" * 64) + " -->",
                "assets": [
                    {
                        "name": "BeatVault-Setup.exe",
                        "size": 37065451,
                        "digest": "sha256:" + ("d" * 64),
                        "browser_download_url": "https://github.com/releases/download/v1.7.4/BeatVault-Setup.exe",
                    },
                    {
                        "name": "BeatVault.exe",
                        "size": 36259808,
                        "browser_download_url": "https://github.com/releases/download/v1.7.4/BeatVault.exe",
                    },
                ],
            }
        ]
        mock_get.return_value = mock_resp

        # Older Windows CI build (#50) inside v1.7.4 detects same-version update (#51)
        older = UpdateChecker(current_version="1.7.4", current_build_number=50, current_build_commit="999aaaa")
        res = older.check_for_updates(manual=True)
        self.assertTrue(res["success"])
        self.assertTrue(res["update_available"])
        self.assertTrue(res["same_version_update"])
        self.assertEqual(res["latest_version"], "1.7.4")
        self.assertEqual(res["latest_build_number"], 51)
        self.assertEqual(res["update_key"], "1.7.4-b51")
        self.assertTrue(res["download_url"].endswith("BeatVault-Setup.exe"))
        self.assertIn("Build #51", res["status_message"])

        # Same CI build (#51 / abc1234) reports up-to-date
        same = UpdateChecker(current_version="1.7.4", current_build_number=51, current_build_commit="abc1234")
        res_same = same.check_for_updates(manual=True)
        self.assertTrue(res_same["success"])
        self.assertFalse(res_same["update_available"])
        self.assertFalse(res_same["same_version_update"])
        self.assertIn("latest build", res_same["status_message"].lower())

    def test_version_build_meta_and_desktop_ui_tokens(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            meta_file = os.path.join(tmpdir, "build_meta.json")
            with open(meta_file, "w", encoding="utf-8") as fh:
                json.dump({"build_number": 77, "commit_sha": "beef777", "built_at": "2026-12-14T14:00:00Z"}, fh)
            with patch("version.os.path.abspath", return_value=os.path.join(tmpdir, "version.py")):
                meta = get_build_meta()
        self.assertEqual(meta["build_number"], 77)
        self.assertEqual(meta["build_commit"], "beef777")

        gui_path = os.path.join(PROJECT_ROOT, "gui", "index.html")
        with open(gui_path, encoding="utf-8") as fh:
            gui_html = fh.read()
        for token in ("same_version_update", "modalLatestLabel", "hydrateBuildBadge", "Same-Version Update Available"):
            self.assertIn(token, gui_html)


@unittest.skipUnless(HAS_UPDATER, "updater module not available")
class TestVersionInfo(unittest.TestCase):
    """Tests for version metadata and API integration."""

    def test_version_info_structure(self):
        info = get_version_info()
        self.assertEqual(__version__, "1.7.4")
        self.assertEqual(info["version"], "1.7.4")
        self.assertEqual(info["app_name"], "BeatVault")
        self.assertIn("github.com", info["repo_url"])

    def test_api_version_endpoint(self):
        api = AppAPI()
        res = api.get_version_info()
        self.assertTrue(res["success"])
        self.assertEqual(res["info"]["version"], __version__)

    def test_launch_update_installer_validation_and_execution(self):
        import tempfile
        api = AppAPI()

        res_empty = api.launch_update_installer("")
        self.assertFalse(res_empty["success"])

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
            bad_ext_path = tf.name
        try:
            res_ext = api.launch_update_installer(bad_ext_path, close_app=False)
            self.assertFalse(res_ext["success"])
        finally:
            if os.path.exists(bad_ext_path):
                os.remove(bad_ext_path)

        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as exe_f:
            valid_exe = exe_f.name
        try:
            with patch("os.startfile", create=True) as mock_start:
                res_ok = api.launch_update_installer(valid_exe, close_app=False)
                self.assertTrue(res_ok["success"])
                mock_start.assert_called_once_with(os.path.abspath(valid_exe))
        finally:
            if os.path.exists(valid_exe):
                os.remove(valid_exe)

    @patch("requests.get")
    def test_startup_update_check_deduplicated_and_auto_popup_wired(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "tag_name": "v1.9.0",
                "name": "BeatVault v1.9.0",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.9.0",
                "assets": [{"name": "BeatVault-Setup.exe", "browser_download_url": "https://example.com/BeatVault-Setup.exe", "size": 1000}],
            }
        ]
        mock_get.return_value = mock_resp

        api = AppAPI()
        res1 = api.check_for_updates(manual=False)
        res2 = api.check_for_updates(manual=False)
        self.assertTrue(res1["update_available"])
        self.assertEqual(res1["latest_version"], "1.9.0")
        self.assertEqual(res2["latest_version"], "1.9.0")
        self.assertEqual(mock_get.call_count, 1)

        res3 = api.check_for_updates(manual=True)
        self.assertTrue(res3["update_available"])
        self.assertEqual(mock_get.call_count, 2)

        gui_path = os.path.join(PROJECT_ROOT, "gui", "index.html")
        with open(gui_path, encoding="utf-8") as fh:
            gui_html = fh.read()
        self.assertIn("presentAutoUpdateModal", gui_html)
        self.assertIn("bv_update_dismissed", gui_html)


if __name__ == "__main__":
    unittest.main()
