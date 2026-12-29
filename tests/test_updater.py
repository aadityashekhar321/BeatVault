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

        checker = UpdateChecker(current_version="1.7.5")
        res = checker.check_for_updates()
        self.assertTrue(res["success"])
        self.assertTrue(res["update_available"])
        self.assertEqual(res["release_tag"], "v1.8.0")
        self.assertEqual(res["latest_version"], "1.8.0")
        self.assertTrue(res["download_url"].endswith("BeatVault-Setup.exe"))

    @patch("requests.get")
    def test_same_version_build_update_detection_and_marker_parsing(self, mock_get):
        parsed = parse_build_marker(
            "Notes\n<!-- bv-build:version=1.7.5;run=51;commit=abc1234;sha256=" + ("d" * 64) + " -->"
        )
        self.assertEqual(parsed["version"], "1.7.5")
        self.assertEqual(parsed["build_number"], 51)
        self.assertEqual(parsed["commit"], "abc1234")
        self.assertEqual(parsed["sha256"], "d" * 64)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "tag_name": "v1.7.5",
                "name": "BeatVault v1.7.5 (Windows Setup & Portable)",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.7.5",
                "body": "**Latest CI Build:** `v1.7.5` • Build `#51` (`abc1234`)\n<!-- bv-build:version=1.7.5;run=51;commit=abc1234;sha256=" + ("d" * 64) + " -->",
                "assets": [
                    {
                        "name": "BeatVault-Setup.exe",
                        "size": 37065451,
                        "digest": "sha256:" + ("d" * 64),
                        "browser_download_url": "https://github.com/releases/download/v1.7.5/BeatVault-Setup.exe",
                    },
                    {
                        "name": "BeatVault.exe",
                        "size": 36259808,
                        "browser_download_url": "https://github.com/releases/download/v1.7.5/BeatVault.exe",
                    },
                ],
            }
        ]
        mock_get.return_value = mock_resp

        # Older Windows CI build (#50) inside v1.7.5 detects same-version update (#51)
        older = UpdateChecker(current_version="1.7.5", current_build_number=50, current_build_commit="999aaaa")
        res = older.check_for_updates(manual=True)
        self.assertTrue(res["success"])
        self.assertTrue(res["update_available"])
        self.assertTrue(res["same_version_update"])
        self.assertEqual(res["latest_version"], "1.7.5")
        self.assertEqual(res["latest_build_number"], 51)
        self.assertEqual(res["update_key"], "1.7.5-b51")
        self.assertTrue(res["download_url"].endswith("BeatVault-Setup.exe"))
        self.assertIn("Build #51", res["status_message"])

        # Same CI build (#51 / abc1234) reports up-to-date
        same = UpdateChecker(current_version="1.7.5", current_build_number=51, current_build_commit="abc1234")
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
        for token in ("same_version_update", "modalLatestLabel", "hydrateBuildBadge", "Same-Version Update Available", "modalWhatsNewTitle", "renderReleaseHighlights", "extractHighlights"):
            self.assertIn(token, gui_html)

    @patch("requests.get")
    def test_release_highlights_extraction_and_ci_changelog_generator(self, mock_get):
        from updater import extract_release_highlights, build_release_summary
        import importlib.util

        sample_body = (
            "<!-- bv-changelog-start -->\n"
            "### What's New in v1.8.0\n"
            "- New (Theme): Add **Midnight Neon** studio accent theme (`Settings > Appearance`)\n"
            "- Fix (Player): Smooth cover glow transition\n"
            "<!-- bv-changelog-end -->\n\n"
            "**Full Changelog**: https://github.com/aadityashekhar321/BeatVault/compare/v1.7.5...v1.8.0\n"
            "**Latest CI Build:** `v1.8.0` • Build `#12` (`abc1234`) • Setup SHA-256: `" + ("a" * 64) + "`\n"
            "<!-- bv-build:version=1.8.0;run=12;commit=abc1234;sha256=" + ("a" * 64) + " -->\n"
        )
        highlights = extract_release_highlights(sample_body)
        self.assertEqual(
            highlights,
            [
                "New (Theme): Add Midnight Neon studio accent theme (Settings > Appearance)",
                "Fix (Player): Smooth cover glow transition",
            ],
        )
        self.assertIn("Midnight Neon", build_release_summary(highlights))

        empty_boilerplate = (
            "**Full Changelog**: https://github.com/aadityashekhar321/BeatVault/compare/v1.7.4...v1.7.5\n"
            "**Latest CI Build:** `v1.7.5` • Build `#9` (`5add62d`) • Setup SHA-256: `" + ("b" * 64) + "`\n"
        )
        self.assertEqual(extract_release_highlights(empty_boilerplate), [])

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {
                "tag_name": "v1.8.0",
                "name": "BeatVault v1.8.0",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.8.0",
                "body": sample_body,
                "assets": [{"name": "BeatVault-Setup.exe", "browser_download_url": "https://example.com/setup.exe", "size": 37000000}],
            }
        ]
        mock_get.return_value = mock_resp
        res = UpdateChecker(current_version="1.7.5").check_for_updates(manual=True)
        self.assertEqual(res["release_highlights"], highlights)
        self.assertIn("(+1 more)", res["release_summary"])

        gen_path = os.path.join(PROJECT_ROOT, ".github", "scripts", "generate_release_notes.py")
        spec = importlib.util.spec_from_file_location("generate_release_notes", gen_path)
        gen_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen_mod)

        self.assertEqual(
            gen_mod.format_commit_highlight("feat(theme): add Midnight Neon accent theme", "windows"),
            "New (Theme): Add Midnight Neon accent theme",
        )
        self.assertIsNone(gen_mod.format_commit_highlight("docs: update README badges", "windows"))
        md = gen_mod.build_release_markdown(
            platform="windows",
            target_tag="v1.8.0",
            app_ver="1.8.0",
            run_num="14",
            short_sha="def9876",
            asset_sha="c" * 64,
            existing_body="- Custom spotlight: Holiday Studio Theme included\n**Latest CI Build:** `v1.8.0` • Build `#13` (`abc1234`)",
            commits_override=[
                "feat(theme): add Midnight Neon accent theme",
                "fix(player): reduce CPU spike on spectrum bars",
                "docs: refresh docs",
            ],
            build_commits_override=["feat(theme): add Midnight Neon accent theme"],
        )
        self.assertIn("Custom spotlight: Holiday Studio Theme included", md)
        self.assertIn("### Latest Build Changes (#14)", md)
        self.assertIn("### What's New in v1.8.0", md)
        self.assertIn("New (Theme): Add Midnight Neon accent theme", md)

        # Platform-pure separation for mixed/cross-platform commits + placeholder stripping
        self.assertIsNone(gen_mod.format_commit_highlight("fix(android): fix SAF URI permission persistence", "windows"))
        self.assertIsNone(gen_mod.format_commit_highlight("fix(desktop): harden browser HTTP/1.1 mode", "android"))
        self.assertEqual(
            gen_mod.format_commit_highlight(
                "fix(ui): deduplicate Android cold-boot library loader, clear empty Desktop skeletons, and upgrade background update checks cleanly",
                "android",
            ),
            "Fix (Ui): Deduplicate Android cold-boot library loader and upgrade background update checks cleanly",
        )
        self.assertEqual(
            gen_mod.format_commit_highlight(
                "fix(ui): deduplicate Android cold-boot library loader, clear empty Desktop skeletons, and upgrade background update checks cleanly",
                "windows",
            ),
            "Fix (Ui): Clear empty Desktop skeletons and upgrade background update checks cleanly",
        )
        self.assertEqual(
            gen_mod.format_commit_highlight(
                "feat(player,vault): hide idle player bar with dismiss control & smart cached vault scan (v1.7.8 / android-v1.7.9)",
                "android",
            ),
            "New (Player, Vault): Hide idle player bar with dismiss control & smart cached vault scan",
        )
        and_md = gen_mod.build_release_markdown(
            platform="android",
            target_tag="android-v1.7.9",
            app_ver="1.7.9",
            run_num="42",
            short_sha="ea49777",
            asset_sha="d" * 64,
            existing_body="Release preparing...\n\n<!-- bv-build:version=1.7.9;run=42;commit=ea49777;sha256=" + ("d" * 64) + " -->",
            commits_override=[
                "feat(player,vault): hide idle player bar with dismiss control & smart cached vault scan (v1.7.8 / android-v1.7.9)",
            ],
            build_commits_override=[],
        )
        self.assertNotIn("Release preparing", and_md)
        self.assertNotIn("v1.7.8", and_md)
        self.assertIn("Fix (Player): Reduce CPU spike on spectrum bars", md)
        self.assertNotIn("refresh docs", md)
        self.assertIn("<!-- bv-build:version=1.8.0;run=14;commit=def9876", md)


@unittest.skipUnless(HAS_UPDATER, "updater module not available")
class TestVersionInfo(unittest.TestCase):
    """Tests for version metadata and API integration."""

    def test_version_info_structure(self):
        info = get_version_info()
        self.assertEqual(__version__, "1.8.5")
        self.assertEqual(info["version"], "1.8.5")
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

    @patch("requests.get")
    def test_download_release_asset_sha256_verification(self, mock_get):
        import hashlib
        import tempfile
        import shutil
        from updater import download_release_asset

        tmp_dir = tempfile.mkdtemp(prefix="beatvault_sha_")
        try:
            payload = b"MZ_FAKE_INSTALLER_PAYLOAD_123456"
            good_sha = hashlib.sha256(payload).hexdigest()

            def make_resp():
                r = MagicMock()
                r.__enter__.return_value = r
                r.__exit__.return_value = False
                r.headers = {"content-length": str(len(payload))}
                r.iter_content.return_value = [payload]
                return r

            mock_get.side_effect = lambda *a, **kw: make_resp()

            ok_res = download_release_asset(
                "https://example.com/BeatVault-Setup.exe",
                dest_folder=tmp_dir,
                expected_sha256=f"sha256:{good_sha}",
            )
            self.assertTrue(ok_res["success"])
            self.assertTrue(ok_res["verified"])
            self.assertEqual(ok_res["sha256"], good_sha)
            self.assertTrue(os.path.isfile(ok_res["file_path"]))

            bad_res = download_release_asset(
                "https://example.com/BeatVault-Setup-Bad.exe",
                dest_folder=tmp_dir,
                expected_sha256="0" * 64,
            )
            self.assertFalse(bad_res["success"])
            self.assertIn("sha-256", bad_res["error"].lower())
            self.assertFalse(os.path.exists(os.path.join(tmp_dir, "BeatVault-Setup-Bad.exe")))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @patch("requests.get")
    def test_concurrent_update_checks_deduplicated(self, mock_get):
        import threading
        import time

        def slow_get(*args, **kwargs):
            time.sleep(0.1)
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = [
                {
                    "tag_name": "v1.9.0",
                    "name": "BeatVault v1.9.0",
                    "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.9.0",
                    "assets": [{"name": "BeatVault-Setup.exe", "browser_download_url": "https://example.com/setup.exe", "size": 100}],
                }
            ]
            return r

        mock_get.side_effect = slow_get
        checker = UpdateChecker(current_version="1.7.6")
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(checker.check_for_updates(manual=False)))
            for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["update_available"] for r in results))
        self.assertEqual(mock_get.call_count, 1)

    @patch("updater.requests.get")
    def test_download_release_asset_rejects_html_and_non_installer(self, mock_get):
        """download_release_asset must reject HTML pages and non-.exe/.msi URLs instead of saving bogus installers."""
        import tempfile, shutil
        from updater import download_release_asset

        html_resp = MagicMock()
        html_resp.headers = {"content-type": "text/html; charset=utf-8"}
        html_resp.raise_for_status = MagicMock()
        html_resp.__enter__ = MagicMock(return_value=html_resp)
        html_resp.__exit__ = MagicMock(return_value=False)
        mock_get.return_value = html_resp

        tmp_dir = tempfile.mkdtemp(prefix="bv_upd_html_")
        try:
            res_html = download_release_asset("https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.9.0", dest_folder=tmp_dir)
            self.assertFalse(res_html["success"])
            self.assertIn("No direct installer", res_html.get("error", ""))

            bin_resp = MagicMock()
            bin_resp.headers = {"content-type": "application/octet-stream", "content-length": "12"}
            bin_resp.raise_for_status = MagicMock()
            bin_resp.__enter__ = MagicMock(return_value=bin_resp)
            bin_resp.__exit__ = MagicMock(return_value=False)
            mock_get.return_value = bin_resp

            res_zip = download_release_asset("https://example.com/BeatVault.zip", dest_folder=tmp_dir)
            self.assertFalse(res_zip["success"])
            self.assertIn("No direct installer", res_zip.get("error", ""))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @patch("updater.requests.get")
    def test_apk_only_release_leaves_desktop_download_url_empty(self, mock_get):
        """Release with no .exe/.msi binary must leave download_url empty instead of falling back to html_url."""
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = [
            {
                "tag_name": "android-v1.9.0",
                "name": "BeatVault v1.9.0",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.9.0",
                "assets": [{"name": "BeatVault-Android.apk", "browser_download_url": "https://example.com/app.apk", "size": 100}],
            }
        ]
        mock_get.return_value = r
        checker = UpdateChecker(current_version="1.7.8")
        info = checker.check_for_updates(manual=True)
        self.assertEqual(info["download_url"], "")

    @patch("updater.requests.get")
    def test_in_place_install_mode_detection_and_asset_routing(self, mock_get):
        """Updater detects installer vs portable mode, picks matching asset, and stages outside Downloads."""
        import shutil
        import tempfile
        from updater import detect_windows_install_mode, get_update_staging_dir

        tmp_inst = tempfile.mkdtemp(prefix="bv_mode_inst_")
        tmp_port = tempfile.mkdtemp(prefix="bv_mode_port_")
        try:
            with open(os.path.join(tmp_inst, "unins000.exe"), "wb") as f:
                f.write(b"MZ")
            with open(os.path.join(tmp_inst, "BeatVault.exe"), "wb") as f:
                f.write(b"MZ")
            with open(os.path.join(tmp_port, "BeatVault.exe"), "wb") as f:
                f.write(b"MZ")

            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "executable", os.path.join(tmp_inst, "BeatVault.exe")):
                self.assertEqual(detect_windows_install_mode(), "installer")

            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "executable", os.path.join(tmp_port, "BeatVault.exe")):
                self.assertEqual(detect_windows_install_mode(), "portable")

            staging = get_update_staging_dir()
            self.assertTrue(os.path.isabs(staging))
            self.assertNotIn("downloads", os.path.basename(staging).lower())

            r = MagicMock()
            r.status_code = 200
            r.json.return_value = [
                {
                    "tag_name": "v1.9.0",
                    "name": "BeatVault v1.9.0",
                    "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.9.0",
                    "assets": [
                        {
                            "name": "BeatVault-Setup.exe",
                            "browser_download_url": "https://example.com/BeatVault-Setup.exe",
                            "size": 1000,
                        },
                        {
                            "name": "BeatVault.exe",
                            "browser_download_url": "https://example.com/BeatVault.exe",
                            "size": 900,
                        },
                    ],
                }
            ]
            mock_get.return_value = r

            with patch("updater.detect_windows_install_mode", return_value="portable"):
                info_port = UpdateChecker(current_version="1.8.4").check_for_updates(manual=True)
            self.assertEqual(info_port["install_mode"], "portable")
            self.assertEqual(info_port["download_url"], "https://example.com/BeatVault.exe")
            self.assertEqual(len(info_port["assets"]), 2)

            with patch("updater.detect_windows_install_mode", return_value="installer"):
                info_inst = UpdateChecker(current_version="1.8.4").check_for_updates(manual=True)
            self.assertEqual(info_inst["install_mode"], "installer")
            self.assertEqual(info_inst["download_url"], "https://example.com/BeatVault-Setup.exe")
        finally:
            shutil.rmtree(tmp_inst, ignore_errors=True)
            shutil.rmtree(tmp_port, ignore_errors=True)

    def test_windows_build_hardening_and_provenance_contracts(self):
        """Verify PyInstaller no-UPX, PE version info, asInvoker manifest, onedir setup & CI provenance."""
        with open(os.path.join(PROJECT_ROOT, "BeatVault.spec"), encoding="utf-8") as sf:
            spec_txt = sf.read()
        self.assertIn("upx=False", spec_txt)
        self.assertIn("VSVersionInfo", spec_txt)
        self.assertIn("asInvoker", spec_txt)
        self.assertIn("BEATVAULT_BUILD_MODE", spec_txt)

        with open(os.path.join(PROJECT_ROOT, "installer", "BeatVault.iss"), encoding="utf-8") as isf:
            iss_txt = isf.read()
        self.assertIn("CloseApplications=yes", iss_txt)
        self.assertIn("RestartApplications=yes", iss_txt)
        self.assertIn("UsePreviousAppDir=yes", iss_txt)
        self.assertIn("runasoriginaluser", iss_txt)

        wf_path = os.path.join(PROJECT_ROOT, ".github", "workflows", "build-release.yml")
        with open(wf_path, encoding="utf-8") as wf:
            wf_txt = wf.read()
        self.assertIn("actions/attest-build-provenance@v2", wf_txt)

    @patch("updater.requests.get")
    def test_prerelease_semver_order_and_portable_sha_isolation(self, mock_get):
        """Verify prereleases rank strictly before final release and portable mode ignores setup SHA256."""
        from updater import UpdateChecker, compare_semver, is_newer_version

        self.assertTrue(is_newer_version("1.8.4", "1.8.4-rc1"))
        self.assertFalse(is_newer_version("1.8.4-rc1", "1.8.4"))
        self.assertEqual(compare_semver("1.8.4-rc1", "1.8.4"), -1)
        self.assertTrue(is_newer_version("1.8.4-rc2", "1.8.4-rc1"))

        setup_sha = "a" * 64
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = [
            {
                "tag_name": "v1.8.5",
                "name": "BeatVault v1.8.5",
                "html_url": "https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.8.5",
                "body": f"<!-- bv-build:version=1.8.5;build_number=55;sha256={setup_sha} -->\n- Release update",
                "assets": [
                    {
                        "name": "BeatVault-Setup.exe",
                        "browser_download_url": "https://example.com/BeatVault-Setup.exe",
                        "size": 1000,
                    },
                    {
                        "name": "BeatVault.exe",
                        "browser_download_url": "https://example.com/BeatVault.exe",
                        "size": 900,
                    },
                ],
            }
        ]
        mock_get.return_value = r

        with patch("updater.detect_windows_install_mode", return_value="portable"):
            port_info = UpdateChecker(current_version="1.8.4").check_for_updates(manual=True)
        self.assertEqual(port_info["download_url"], "https://example.com/BeatVault.exe")
        self.assertEqual(port_info["installer_sha256"], "")

        with patch("updater.detect_windows_install_mode", return_value="installer"):
            inst_info = UpdateChecker(current_version="1.8.4").check_for_updates(manual=True)
        self.assertEqual(inst_info["download_url"], "https://example.com/BeatVault-Setup.exe")
        self.assertEqual(inst_info["installer_sha256"], setup_sha)


if __name__ == "__main__":
    unittest.main()
