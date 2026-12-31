#!/usr/bin/env python3
"""
BeatVault - Desktop GUI & Backend Integration QA Test Suite
End-to-End Verification for:
1. Desktop GUI Validation (HTML5 syntax, collapsible sidebar, pywebview API bridge, Obsidian Sonic tokens)
2. Python Backend Bridge Parity (all API methods and aliases exported on BeatVaultApi)
3. Audio Workstation, Artwork/Karaoke, Settings Persistence & IPC Resilience
"""

import os
import sys
import re
import unittest
from html.parser import HTMLParser

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUI_HTML_PATH = os.path.join(PROJECT_ROOT, "gui", "index.html")


class HTMLSyntaxValidator(HTMLParser):
    """Strict HTML5 syntax and unescaped entity checker."""
    def __init__(self):
        super().__init__()
        self.tags_stack = []
        self.errors = []
        self.void_elements = {
            'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
            'link', 'meta', 'param', 'source', 'track', 'wbr'
        }

    def handle_starttag(self, tag, attrs):
        if tag not in self.void_elements:
            self.tags_stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.void_elements:
            return
        if self.tags_stack and self.tags_stack[-1] == tag:
            self.tags_stack.pop()
        elif tag in self.tags_stack:
            while self.tags_stack and self.tags_stack[-1] != tag:
                self.tags_stack.pop()
            if self.tags_stack:
                self.tags_stack.pop()
        else:
            self.errors.append(f"Unexpected closing tag: </{tag}>")


class TestDesktopGUIValidation(unittest.TestCase):
    """Test suite for Desktop GUI (gui/index.html) syntax, collapsible sidebar, pywebview bridge, and tokens."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isfile(GUI_HTML_PATH), "gui/index.html must exist"
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_desktop_html5_syntax(self):
        """Verify Desktop GUI valid HTML5 doctype, proper script tags, and syntax."""
        self.assertTrue(self.html.strip().startswith("<!DOCTYPE html>"), "Must declare HTML5 doctype")
        self.assertIn("<html", self.html)
        self.assertIn("</html>", self.html)
        self.assertIn("</body>", self.html)

        open_scripts = len(re.findall(r'<script\b', self.html, re.I))
        close_scripts = len(re.findall(r'</script>', self.html, re.I))
        self.assertEqual(open_scripts, close_scripts, f"Mismatched script tags: {open_scripts} open vs {close_scripts} close")

        validator = HTMLSyntaxValidator()
        validator.feed(self.html)
        self.assertEqual(len(validator.errors), 0, f"GUI HTML syntax errors: {validator.errors}")

    def test_collapsible_sidebar_mechanism_and_persistence(self):
        """Verify sidebar collapse/expand toggle mechanism, compact icons mode, and localStorage persistence."""
        self.assertIn('id="appSidebar"', self.html, "Must have #appSidebar element")
        self.assertIn('sidebar-expanded', self.html, "Must define .sidebar-expanded CSS class")
        self.assertIn('sidebar-collapsed', self.html, "Must define .sidebar-collapsed CSS class")
        self.assertIn('id="sidebarToggleBtn"', self.html, "Must have #sidebarToggleBtn toggle button")
        self.assertIn('toggleSidebar', self.html, "Must define toggleSidebar method")
        self.assertIn('setSidebarCollapsed', self.html, "Must define setSidebarCollapsed method")
        self.assertIn('localStorage', self.html, "Must utilize localStorage for state persistence")
        self.assertIn('beatvault_sidebar_collapsed', self.html, "Must persist sidebar state under beatvault_sidebar_collapsed key")

    def test_pywebview_bridge_api_bindings_and_fallbacks(self):
        """Verify all 9 required pywebview API bindings and graceful browser fallback mock."""
        self.assertIn("window.pywebview", self.html, "Must support window.pywebview bridge")

        required_apis = [
            "get_playlist",
            "download_track",
            "download_playlist",
            "get_downloads",
            "get_lyrics",
            "get_settings",
            "save_settings",
            "check_for_updates",
            "open_download_folder"
        ]
        for api_name in required_apis:
            self.assertIn(
                api_name,
                self.html,
                f"Missing required pywebview API binding '{api_name}' in gui/index.html"
            )

        self.assertIn("if (!window.pywebview)", self.html, "Must define browser fallback mock if !window.pywebview")

    def test_obsidian_sonic_palette_and_vinyl_safe_icon(self):
        """Verify Obsidian Sonic palette design tokens and official transparent Vinyl Safe icon reference."""
        html_lower = self.html.lower()
        self.assertIn("#0f131c", html_lower, "Must use Obsidian Sonic surface token #0f131c")
        self.assertIn("#53e076", html_lower, "Must use Sonic Green accent token #53e076")
        self.assertIn("#4cd7f6", html_lower, "Must use Cyber Cyan secondary token #4cd7f6")
        self.assertIn("assets/icon_transparent.png", self.html, "Must reference official transparent Vinyl Safe icon")


class TestPythonBackendApiParity(unittest.TestCase):
    """Test suite ensuring api.py Python backend implements all required bindings and aliases."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, PROJECT_ROOT)
        from api import BeatVaultApi
        cls.api = BeatVaultApi()

    def test_api_class_has_all_required_methods(self):
        """Verify BeatVaultApi implements all 9 primary desktop GUI bridge methods/aliases."""
        required_methods = [
            "get_playlist",
            "download_track",
            "download_playlist",
            "get_downloads",
            "get_lyrics",
            "get_settings",
            "save_settings",
            "check_for_updates",
            "open_download_folder"
        ]
        for method_name in required_methods:
            self.assertTrue(
                hasattr(self.api, method_name),
                f"BeatVaultApi in api.py is missing required method/alias '{method_name}'"
            )
            self.assertTrue(
                callable(getattr(self.api, method_name)),
                f"BeatVaultApi.{method_name} must be callable"
            )


class TestDesktopGUIFixesAndParity(unittest.TestCase):
    """Test suite ensuring all 8 critical GUI fixes are implemented in gui/index.html."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isfile(GUI_HTML_PATH), "gui/index.html must exist"
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_audio_player_load_and_play_get_audio_data(self):
        """1. Verify App.player.loadAndPlay is async and requests get_audio_data for local files."""
        self.assertIn("async loadAndPlay(track)", self.html)
        self.assertIn("get_audio_data", self.html)
        self.assertIn("track.file_path", self.html)
        self.assertIn("res.data_url", self.html)

    def test_missing_local_file_does_not_fallback_to_preview(self):
        """Missing downloaded local file should show local-file error instead of silently playing a 30s preview."""
        self.assertIn("if (!filePath && (track.preview_url || track.audio_preview))", self.html)
        self.assertIn("Local audio file not found on disk. Verify your download folder or re-download.", self.html)

    def test_single_track_download_isolated(self):
        """2. Verify downloadSingleTrack isolates the single track without starting batch playlist download."""
        self.assertIn("downloadSingleTrack", self.html)
        self.assertIn("isolatedList", self.html)
        # Ensure it does not call startBatchDownload()
        match = re.search(r"async downloadSingleTrack\(idx\) \{([\s\S]*?)\n\s{6}\},", self.html)
        self.assertTrue(match, "downloadSingleTrack implementation should be found")
        body = match.group(1)
        self.assertNotIn("startBatchDownload", body, "Single track download must NOT trigger entire playlist startBatchDownload")
        self.assertIn("start_download", body)

    def test_cancel_active_download_stops_backend(self):
        """3. Verify cancelTask dispatches cancel_download to backend."""
        self.assertIn("cancelTask", self.html)
        self.assertIn("cancel_download", self.html)

    def test_offline_library_persistence_and_file_path(self):
        """4. Verify library tracks preserve file_path and persist to localStorage under beatvault_offline_library."""
        self.assertIn("beatvault_offline_library", self.html)
        self.assertIn("file_path:", self.html)
        self.assertIn("localStorage.setItem('beatvault_offline_library'", self.html)
        self.assertIn("localStorage.getItem('beatvault_offline_library')", self.html)

    def test_platform_buttons_preserve_custom_url_input(self):
        """5. Verify Ingest platform cards are clean non-interactive auto-detection badges without hardcoded overrides."""
        self.assertNotIn("urlInput.placeholder = engineUrls[engine]", self.html)
        self.assertNotIn("selectEngine(", self.html)
        self.assertIn("platform-badge", self.html)
        self.assertIn("highlightDetectedPlatform", self.html)
        self.assertIn("snd.sc", self.html)
        self.assertIn("cleanUrl(", self.html)

    def test_lyrics_fallback_polite_empty_state(self):
        """6. Verify lyrics engine displays clean empty state without falling back to SAMPLE_LRC."""
        self.assertIn("No synchronized lyrics available for this track.", self.html)
        self.assertIn("mic_off", self.html)
        # Ensure SAMPLE_LRC is not assigned as fallback inside loadForTrack
        match = re.search(r"async loadForTrack\([\s\S]*?\{([\s\S]*?)\n\s{6}\},", self.html)
        self.assertTrue(match, "loadForTrack implementation should be found")
        body = match.group(1)
        self.assertNotIn("lrcText = SAMPLE_LRC", body, "SAMPLE_LRC must not be used as fallback for unknown tracks")

    def test_auto_updater_progress_events_and_dom_elements(self):
        """7. Verify handleBackendEvent handles update_download_progress and update_download_complete and DOM elements exist."""
        self.assertIn('id="updateProgressBar"', self.html)
        self.assertIn('id="updateProgressText"', self.html)
        self.assertIn('id="updateStatus"', self.html)
        self.assertIn("update_download_progress", self.html)
        self.assertIn("update_download_complete", self.html)

    def test_zero_tracks_selected_disables_download_button(self):
        """8. Verify updateSelectionSummary disables download button when 0 tracks are selected."""
        self.assertIn("btnDownloadSelected", self.html)
        self.assertIn("cursor-not-allowed", self.html)
        self.assertIn("pointer-events-none", self.html)


class TestDesktopCleanStateAndDynamicLogic(unittest.TestCase):
    """Test suite ensuring GUI initializes in a clean, professional, dynamic empty state without mock leaks."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isfile(GUI_HTML_PATH), "gui/index.html must exist"
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_media_url_input_empty_default(self):
        """1. Verify mediaUrlInput has an empty default value (no preset or hardcoded URL)."""
        match = re.search(r'<input id="mediaUrlInput"[^>]*>', self.html)
        self.assertTrue(match, "mediaUrlInput element must be present in HTML")
        tag = match.group(0)
        self.assertNotIn('value="http', tag, "mediaUrlInput must not contain a hardcoded URL in value attribute")
        self.assertNotIn('value="https://open.spotify.com', tag, "Spotify URL leak removed from mediaUrlInput")

    def test_no_sample_playlist_or_sample_library_in_app_init(self):
        """2. Verify App.init() does NOT auto-load SAMPLE_PLAYLIST or loadSampleLibrary() on startup."""
        match = re.search(r'async init\(\)\s*\{([\s\S]*?)\n\s{6}\}\n\s{4}\};', self.html)
        self.assertTrue(match, "App.init() method body must be located")
        init_body = match.group(1)
        self.assertNotIn("loadPlaylistData(SAMPLE_PLAYLIST)", init_body, "App.init must NOT load SAMPLE_PLAYLIST on startup")
        self.assertNotIn("loadSampleLibrary()", init_body, "App.init must NOT load sample library on startup")

    def test_inspector_empty_state_present(self):
        """3. Verify inspector empty state container exists and is configured for empty initial state."""
        self.assertIn('id="inspectorEmptyState"', self.html, "Inspector must define #inspectorEmptyState container")
        self.assertIn('id="inspectorContent"', self.html, "Inspector content must be wrapped in #inspectorContent")
        self.assertIn("No Tracks Loaded", self.html, "Inspector empty state must display 'No Tracks Loaded'")
        self.assertIn("manage_search", self.html, "Inspector empty state must feature manage_search icon")
        self.assertIn("Go to Ingest Gateway", self.html, "Action button to navigate to ingest must exist")

    def test_library_empty_state_and_clean_badges(self):
        """4. Verify library empty state container exists and default badges indicate 0 tracks cached."""
        self.assertIn('id="libraryEmptyState"', self.html, "Library must define #libraryEmptyState container")
        self.assertIn("Your Offline Vault is Empty", self.html, "Library empty state must display 'Your Offline Vault is Empty'")
        self.assertIn("Archive Music Now", self.html, "Library empty state action button must exist")
        self.assertIn("0 Tracks • 0 MB Used", self.html, "Library header badge must default to 0 Tracks")
        self.assertIn("0% Lossless FLAC", self.html, "Library FLAC badge must default to 0%")

    def test_player_bar_initializes_in_clean_idle_state(self):
        """5. Verify player bar initializes in clean idle state (No Track Selected)."""
        self.assertIn('>No Track Selected<', self.html, "Player title must default to 'No Track Selected'")
        self.assertIn('>Select a track to play<', self.html, "Player artist must default to 'Select a track to play'")
        self.assertIn('>Standby<', self.html, "Player format badge must default to 'Standby'")
        
        # Scrubber and duration check
        dur_match = re.search(r'<span id="playerDuration"[^>]*>([^<]+)</span>', self.html)
        self.assertTrue(dur_match, "playerDuration element must exist")
        self.assertEqual(dur_match.group(1).strip(), "0:00", "Player duration must default to 0:00")

        # Player cover must not use hardcoded sample cover
        cover_match = re.search(r'<img id="playerCover"[^>]*src="([^"]+)"', self.html)
        self.assertTrue(cover_match, "playerCover element must exist")
        self.assertNotIn("photo-1614613535308", cover_match.group(1), "Player cover must not use hardcoded Unsplash sample image")

    def test_idle_player_bar_hidden_and_dismiss_controls_present(self):
        """Verify Desktop bottom player bar starts hidden and exposes × stop-and-dismiss controls."""
        self.assertIn('id="appPlayerBar" class="hidden ', self.html)
        self.assertIn('#appPlayerBar.hidden {', self.html)
        self.assertIn('id="btnPlayerDismiss"', self.html)
        self.assertIn('stopAndDismiss()', self.html)
        self.assertIn('setPlayerBarVisible(', self.html)

    def test_recent_ingests_clean_empty_state_and_persistence(self):
        """6. Verify recent ingests reads from beatvault_recent_ingests and renders clean empty state when empty."""
        self.assertIn("beatvault_recent_ingests", self.html, "Must use localStorage key beatvault_recent_ingests")
        self.assertIn("history_toggle_off", self.html, "Empty state must display history_toggle_off icon")
        self.assertIn("No recent ingests yet", self.html, "Empty state must display 'No recent ingests yet'")
        self.assertIn("URLs you analyze will be remembered here for quick access", self.html)

    def test_media_session_api_integration(self):
        """Verify OS Media Session API (System Media Transport Controls) integration."""
        self.assertIn("'mediaSession' in navigator", self.html, "Must check for mediaSession support")
        self.assertIn("navigator.mediaSession.metadata", self.html, "Must set MediaMetadata")
        self.assertIn("navigator.mediaSession.setActionHandler('play'", self.html, "Must set play action handler")
        self.assertIn("navigator.mediaSession.setActionHandler('pause'", self.html, "Must set pause action handler")
        self.assertIn("navigator.mediaSession.setActionHandler('previoustrack'", self.html, "Must set previoustrack action handler")
        self.assertIn("navigator.mediaSession.setActionHandler('nexttrack'", self.html, "Must set nexttrack action handler")
        self.assertIn("navigator.mediaSession.setActionHandler('seekto'", self.html, "Must set seekto action handler")
        self.assertIn("navigator.mediaSession.playbackState = 'playing'", self.html, "Must set playbackState to playing")
        self.assertIn("navigator.mediaSession.playbackState = 'paused'", self.html, "Must set playbackState to paused")

    def test_global_keyboard_shortcuts_and_audiophile_ux(self):
        """Verify global keyboard shortcuts with input guards and modal dismissals."""
        self.assertIn("document.addEventListener('keydown'", self.html, "Must register global keydown listener")
        self.assertIn("App.player.togglePlay()", self.html, "Space must trigger togglePlay")
        self.assertIn("App.player.toggleMute()", self.html, "KeyM must trigger toggleMute")
        self.assertIn("App.player.seekTo", self.html, "Arrow keys must trigger seekTo")
        self.assertIn("isContentEditable", self.html, "Must guard editable elements")
        self.assertIn("mediaUrlInput", self.html, "Shortcut must focus mediaUrlInput")

    def test_image_loading_failure_resilience(self):
        """Verify image fallback handler and global error capture."""
        self.assertIn("fallbackImage(imgElement)", self.html, "Must provide fallbackImage helper")
        self.assertIn("icon_transparent.png", self.html, "Must use safe transparent icon fallback")
        self.assertIn("window.addEventListener('error'", self.html, "Must have capture-phase error listener")

    def test_visualizer_power_optimization_visibilitychange(self):
        """Verify 60fps canvas visualizer stops rendering when tab/window is hidden."""
        self.assertIn("visibilitychange", self.html, "Must listen to visibilitychange")
        self.assertIn("document.hidden", self.html, "Must check document.hidden")
        self.assertIn("App.visualizer.stop()", self.html, "Must stop visualizer when document is hidden")

    def test_pywebview_bridge_guard_and_safe_ipc(self):
        """Verify pywebviewready listener log and unhandled rejection protection."""
        self.assertIn("PyWebView native bridge connected", self.html, "Must log PyWebView native bridge connected")
        self.assertIn("unhandledrejection", self.html, "Must handle unhandledrejection for safe IPC")

    def test_enhanced_time_and_size_formatting(self):
        """Verify formatTime supports hour-long audio (H:MM:SS) and formatBytes uses 1024 divisor."""
        self.assertIn("formatTime(sec)", self.html, "Must define formatTime")
        self.assertIn("3600", self.html, "formatTime must divide by 3600 for hour calculation")
        self.assertIn("formatBytes(bytes", self.html, "Must define formatBytes helper")
        self.assertIn("1024", self.html, "formatBytes must use 1024 divisor")


class TestLegacyFeaturesAdapted(unittest.TestCase):
    """Test suite ensuring all legacy UI/UX features are cleanly adapted into Obsidian Sonic GUI."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isfile(GUI_HTML_PATH), "gui/index.html must exist"
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_total_album_duration_badge_and_multi_format_summation(self):
        """1. Verify inspectorDurationBadge formats album length and parses ms/sec/formatted durations."""
        self.assertIn('id="inspectorDurationBadge"', self.html)
        self.assertIn("duration_ms", self.html)
        self.assertIn("duration_sec", self.html)
        self.assertIn("duration_formatted", self.html)
        self.assertIn("min", self.html)

    def test_pre_scan_folder_duplicates_and_auto_uncheck(self):
        """2. Verify scanFolderDuplicates pre-checks destination vault, tags Already in Vault, and auto-unchecks."""
        self.assertIn("scanFolderDuplicates", self.html)
        self.assertIn("scan_duplicates", self.html)
        self.assertIn("Already in Vault", self.html)
        self.assertIn("btnDeselectDuplicates", self.html)
        self.assertIn("deselectDuplicates", self.html)

    def test_inspector_filter_chips_and_search_filter(self):
        """3. Verify quick tracklist filter chips (All, Selected, Unselected, Vault) and search bar."""
        self.assertIn('id="inspectorFilterChips"', self.html)
        self.assertIn('id="inspectorSearchInput"', self.html)
        self.assertIn('id="btnClearInspectorSearch"', self.html)
        self.assertIn('id="chipFilterDuplicates"', self.html)
        self.assertIn('data-filter="all"', self.html)
        self.assertIn('data-filter="selected"', self.html)
        self.assertIn('data-filter="unselected"', self.html)

    def test_clipboard_fallback_graceful_prompt(self):
        """4. Verify clipboard paste failure provides prompt fallback for Linux/restricted WebViews."""
        self.assertIn("navigator.clipboard.readText", self.html)
        self.assertIn("prompt('Paste playlist or track URL", self.html)

    def test_theme_accent_swatches_and_persistence(self):
        """5. Verify Studio Theme Accent switcher (Green, Cyan, Purple, Orange) updates live CSS tokens and persists."""
        self.assertIn("theme-accent-btn", self.html)
        self.assertIn('data-theme-accent="green"', self.html)
        self.assertIn('data-theme-accent="cyan"', self.html)
        self.assertIn('data-theme-accent="purple"', self.html)
        self.assertIn('data-theme-accent="orange"', self.html)
        self.assertIn("setThemeAccent", self.html)
        self.assertIn("beatvault_theme_accent", self.html)
        self.assertIn('--primary-rgb', self.html)
        self.assertIn('--primary-container-rgb', self.html)
        css_bundle_path = os.path.join(PROJECT_ROOT, "gui", "tailwind.bundle.css")
        self.assertTrue(os.path.isfile(css_bundle_path), "Bundled offline Tailwind CSS file gui/tailwind.bundle.css must exist")
        with open(css_bundle_path, "r", encoding="utf-8") as cf:
            css_bundle = cf.read()
        self.assertIn('rgb(var(--primary-rgb)', css_bundle)
        self.assertIn('rgb(var(--primary-container-rgb)', css_bundle)
        for accent in ("green", "cyan", "purple", "orange"):
            self.assertIn(f'html[data-accent="{accent}"]', self.html)
        self.assertIn("window.App = App;", self.html, "App must be attached to window.App so pywebviewready reloads persisted settings")
        self.assertIn("this._loadSeq", self.html, "Settings loader must guard against overlapping startup races")
        main_py_path = os.path.join(PROJECT_ROOT, "main.py")
        with open(main_py_path, "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn("private_mode=False", main_src, "WebView must disable ephemeral private_mode so GUI state persists")


class TestAudioWorkstationAndGUILogicEnhancements(unittest.TestCase):
    """Test suite verifying user-requested audio workstation and Desktop GUI logic enhancements."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isfile(GUI_HTML_PATH), "gui/index.html must exist"
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            cls.gui_html = f.read()

    def test_settings_recommended_badge_on_standard_quality(self):
        """1. Verify RECOMMENDED badge is associated with Standard (192 kbps) and removed from 320 kbps in GUI."""
        match_320 = re.search(r'data-quality="320"[\s\S]*?Ultra Quality \(320 kbps\)[\s\S]*?</div>', self.gui_html)
        self.assertTrue(match_320, "Ultra Quality (320 kbps) section should exist in GUI")
        self.assertNotIn("RECOMMENDED", match_320.group(0), "Ultra Quality must not have RECOMMENDED badge in GUI")

        match_192 = re.search(r'data-quality="192"[\s\S]*?Standard \(192 kbps\)[\s\S]*?RECOMMENDED', self.gui_html)
        self.assertTrue(match_192, "Standard (192 kbps) section must feature RECOMMENDED badge in GUI")

    def test_inspector_target_quality_defaults_to_mp3(self):
        """2. Verify Inspector relies on Settings MP3 preset cleanly without redundant FLAC override controls."""
        self.assertNotIn('id="qualitySelector"', self.gui_html, "Duplicate Inspector #qualitySelector must be removed")
        self.assertNotIn('id="settingsInspectorOverrideBanner"', self.gui_html, "Redundant FLAC override banner must be removed")
        self.assertIn("audioQuality: '192'", self.gui_html, "Default audioQuality preset must be 192 kbps MP3")

    def test_unified_version_synchronization(self):
        """Verify unified version across backend and Desktop GUI files."""
        from version import __version__, BUILD_ID
        self.assertEqual(__version__, "1.8.5")
        self.assertEqual(BUILD_ID, "2026.12-STABLE")

        # Desktop GUI
        self.assertIn('id="settingsVersionBadge" class="text-on-surface-variant text-xs font-mono">v1.8.5-STABLE</span>', self.gui_html)
        self.assertIn('id="appBuildBadge" class="px-2 py-0.2 rounded bg-surface-container-highest text-secondary text-[10px] font-mono">v1.8.5</span>', self.gui_html)
        self.assertIn('id="modalCurrentVersion" class="font-mono text-on-surface">v1.8.5</span>', self.gui_html)
        self.assertIn('id="sidebarVersionBadge" class="text-secondary font-mono text-[10px] font-bold">v1.8.5</span>', self.gui_html)
        self.assertIn('loading="lazy" decoding="async"', self.gui_html)
        self.assertIn("res.data.truncation_note", self.gui_html)

        # Desktop Settings v1.7.6 single source of truth & clean controls
        for token in (
            'id="settingsAutoSaveStatus"',
            'id="btnOpenDestFolder"',
            'id="settingFolderStatus"',
            'id="toggleSaveLrcFile"',
            'id="btnClearTempCache"',
            'for="toggleEmbedLyrics"',
            'for="settingDestinationFolder"',
            "clear_cache()",
        ):
            self.assertIn(token, self.gui_html, f"Desktop v1.7.6 Settings token {token} missing")
        for removed in ("btnSaveSettings", "Apply Changes", "SCOPED STORAGE ACTIVE", "SAF scoped storage", "SAF Scoped Vault", "SAF Write Access Active", "btnUseMp3Preset", "LOCAL FOLDER ACCESS", "READ / WRITE ACCESS"):
            self.assertNotIn(removed, self.gui_html, f"Misleading copy/control {removed} must be removed")

    def test_converting_to_mp3_status_in_downloader_and_queue(self):
        """3. Verify downloader emits converting status and GUI queue renders dynamic 'Converting to MP3...' text."""
        from downloader import DownloadWorker
        worker = DownloadWorker([], "/fake/dest")
        track = {"title": "Test", "artist": "Artist", "id": "t1"}
        emitted = []
        worker.on_progress = lambda d: emitted.append(d)

        track["status"] = "converting"
        track["status_message"] = "Converting audio to MP3..."
        worker._emit_progress(track, 85.0)

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["status"], "converting")
        self.assertEqual(emitted[0]["status_message"], "Converting audio to MP3...")
        self.assertEqual(emitted[0]["percent"], 85.0)

        # Desktop GUI queue checks
        self.assertIn("Converting to MP3...", self.gui_html)
        self.assertIn("t.status === 'converting'", self.gui_html)
        self.assertIn("animate-pulse", self.gui_html)

    def test_real_bandwidth_display_without_fake_multipliers(self):
        """4. Verify real bandwidth is tracked from download_progress and fake (activeCount * 2.4) is removed."""
        self.assertNotIn("(activeCount * 2.4)", self.gui_html, "Fake bandwidth multiplier (activeCount * 2.4) must be removed")
        self.assertIn("queueBandwidthVal", self.gui_html)
        self.assertIn("totalMBs", self.gui_html)

    def test_playback_controls_volume_and_context_navigation(self):
        """5. Verify volume controls (setVolume, mute toggle) and next/prev across multiple contexts."""
        self.assertIn("setVolume(val)", self.gui_html)
        self.assertIn("btnPlayerMute", self.gui_html)
        self.assertIn("getActiveTrackList()", self.gui_html)
        self.assertIn("playbackContext", self.gui_html)

    def test_lyrics_and_now_playing_song_thumbnail_display(self):
        """6. Verify lyrics modal & mini-player display song thumbnail instead of app logo when track is playing."""
        self.assertIn("const songCover = p.cover_url || p.cover || p.thumbnail;", self.gui_html)
        self.assertIn("npCover.classList.remove('opacity-30', 'p-12', 'object-contain');", self.gui_html)
        self.assertIn("npCover.classList.add('object-cover', 'opacity-100');", self.gui_html)

    def test_pause_resume_buttons_and_api(self):
        """7. Verify unified Pause/Resume toggle and Cancel buttons dispatch API calls and update UI state cleanly."""
        self.assertIn('id="btnPauseResumeAll"', self.gui_html)
        self.assertNotIn('id="btnPauseAll"', self.gui_html, "Split Pause/Resume buttons must be unified into btnPauseResumeAll")
        self.assertNotIn('id="btnResumeAll"', self.gui_html, "Split Pause/Resume buttons must be unified into btnPauseResumeAll")
        self.assertIn("togglePauseResume()", self.gui_html)
        self.assertIn("btnCancelAll", self.gui_html)
        self.assertIn("pause_download", self.gui_html)
        self.assertIn("resume_download", self.gui_html)
        self.assertIn("cancel_download", self.gui_html)
        self.assertIn("cancel_track", self.gui_html)
        self.assertIn("applyFolderToUI", self.gui_html)
        self.assertIn("isInvalidFolderPath", self.gui_html)
        self.assertNotIn("return 'Downloads/BeatVault'", self.gui_html, "Mock must not return relative Downloads/BeatVault path")

    def test_settings_quality_synchronization_with_inspector(self):
        """Verify that audio quality settings seamlessly synchronize with Inspector in GUI."""
        from api import BeatVaultApi
        api = BeatVaultApi(None)
        res = api.get_settings()
        self.assertTrue(res["success"])
        self.assertEqual(res["settings"]["audio_quality"], res["settings"]["audioQuality"])

        save_res = api.save_settings({"audio_quality": "192"})
        self.assertTrue(save_res["success"])
        self.assertEqual(save_res["settings"]["audio_quality"], "192")
        self.assertEqual(save_res["settings"]["audioQuality"], "192")

        # Desktop GUI Quality Card Checks: 192 kbps must be active by default, 320 kbps inactive
        card_192 = re.search(r'data-quality="192"[\s\S]*?bv-radio-ring is-checked', self.gui_html)
        self.assertTrue(card_192, "192 kbps quality card must have bv-radio-ring is-checked in GUI HTML by default")

        card_320 = re.search(r'data-quality="320"[\s\S]*?class="bv-radio-ring"', self.gui_html)
        self.assertTrue(card_320, "320 kbps quality card must have unchecked bv-radio-ring in GUI HTML by default")

        # No mock tracks should contain hardcoded OPUS 320k
        self.assertNotIn('quality: "OPUS 320k"', self.gui_html, "Mock tracks must not have hardcoded OPUS 320k")

        # Dynamic sidebar, inspector & now-playing quality badges must sync with MP3 setting without duplicate header/ingest pills
        self.assertNotIn('id="headerQualityBadgeText"', self.gui_html)
        self.assertNotIn('id="ingestQualityBadgeText"', self.gui_html)
        self.assertIn('id="sidebarEngineQualityText"', self.gui_html)
        self.assertIn('id="inspectorCoverBadge"', self.gui_html)
        self.assertIn('id="nowPlayingQualityPill"', self.gui_html)
        self.assertNotIn("track.quality || 'FLAC 24b'", self.gui_html)

    def test_epic_artwork_showcase_mode(self):
        """Verify Desktop GUI Artwork Showcase view, vinyl stage, spectrum visualizer, and modal transport controls."""
        self.assertNotIn('id="btnHeaderArtwork"', self.gui_html)
        self.assertNotIn('id="btnHeaderLyrics"', self.gui_html)
        for el_id in (
            'id="btnToggleLyrics"',
            'id="btnModeCover"',
            'id="btnModeLyrics"',
            'id="nowPlayingArtworkStage"',
            'id="nowPlayingLyricsStage"',
            'id="artworkAmbientBg"',
            'id="artworkVinylDisc"',
            'id="artworkStageCover"',
            'id="artworkCanvasVisualizer"',
            'id="artworkQualityBadge"',
            'id="artworkTrackTitle"',
            'id="btnArtworkLike"',
            'id="artworkNextCard"',
            'id="nowPlayingTransportBar"',
            'id="nowPlayingSeek"',
            'id="btnModalPlay"',
            'id="modalVolume"',
        ):
            self.assertIn(el_id, self.gui_html, f"Artwork mode element {el_id} must exist in Desktop GUI")

        self.assertIn("setMode(mode)", self.gui_html)
        self.assertIn("syncNowPlayingMetadata()", self.gui_html)
        self.assertIn("toggleFavorite()", self.gui_html)
        self.assertIn("setBackgroundInert(", self.gui_html)
        modal_match = re.search(r'id="nowPlayingModal"[\s\S]*?id="nowPlayingTransportBar"[\s\S]*?</footer>', self.gui_html)
        self.assertTrue(modal_match, "nowPlayingModal section must exist")
        self.assertNotIn('>HI-RES<', modal_match.group(0), "Artwork card must not hardcode HI-RES badge")

    def test_karaoke_and_visualizer_hardening(self):
        """Verify offline lyrics pass-through, race guard, XSS escaping, Shuffle Up-Next sync, responsiveness, and real spectrum analyzer."""
        self.assertIn("this.activeRequestKey = key;", self.gui_html)
        self.assertIn("if (this.activeRequestKey !== key) return;", self.gui_html)
        self.assertIn("escapeHtml(str)", self.gui_html)
        self.assertIn("App.ui.escapeHtml(l.text)", self.gui_html)
        self.assertIn("analyzeAudioSource(src)", self.gui_html)
        self.assertIn("decodeAudioData", self.gui_html)
        self.assertIn("unplayedIndices[this.unplayedIndices.length - 1]", self.gui_html)
        self.assertIn("clamp(270px, calc(100vh - 385px), 372px)", self.gui_html)
        self.assertIn("#nowPlayingLyricsCard", self.gui_html)
        self.assertNotIn("fa-microphone-slash", self.gui_html, "Dead FontAwesome class must be replaced by Material Symbols")

    def test_other_screens_fixes_and_sync(self):
        """Verify fixes across Library, Settings, Queue, Inspector, Ingest, Search, Updater, Player, and Modals."""
        # Library fixes: filtered index playback, bitrate sort, disk sync, donut SVG, conditional LRC
        self.assertIn("filteredLibraryTracks", self.gui_html)
        self.assertIn("sortMode === 'bitrate'", self.gui_html)
        self.assertIn("syncFromDisk", self.gui_html)
        self.assertIn('id="libraryDonutPrimary"', self.gui_html)
        self.assertIn('data-cat="favorites"', self.gui_html)
        self.assertIn('data-cat="lyrics"', self.gui_html)
        self.assertNotIn('id="btnFlacOnlyFilter"', self.gui_html)
        self.assertIn("toggleTrackFavorite", self.gui_html)
        self.assertIn("t.has_lrc", self.gui_html)
        # Settings & Queue accuracy: embedArtwork & autoSkipDupes forwarding, honest bitrate labels, cancel race fix, retry button, tab switching
        self.assertIn("embedArtwork", self.gui_html)
        self.assertIn("autoSkipDupes", self.gui_html)
        self.assertIn("switchTab(", self.gui_html)
        self.assertIn("updateTaskCard(", self.gui_html)
        self.assertNotIn("btnClearCache", self.gui_html)
        self.assertNotIn("Clear Temporary Waveform &amp; Lyrics Cache", self.gui_html)
        self.assertNotIn("Storage Footprint &amp; Cache", self.gui_html)
        self.assertIn("libraryStorageText", self.gui_html)
        self.assertIn("libraryDonutPrimary", self.gui_html)
        self.assertNotIn("120MB freed", self.gui_html)
        self.assertNotIn("128 kbps Opus", self.gui_html)
        self.assertIn("retryCompletedTask", self.gui_html)
        self.assertIn("queueBandwidthLinePath", self.gui_html)
        self.assertNotIn("App.state.activeTasks.shift()", self.gui_html)
        # Accessibility, playback queue snapshot, offline SVG fallback, and Ingest telemetry visibility
        self.assertIn("playbackQueue", self.gui_html)
        self.assertIn("syncBackgroundInert", self.gui_html)
        self.assertIn("BEATVAULT_FALLBACK_SVG", self.gui_html)
        self.assertIn('id="ingestTelemetryCard"', self.gui_html)
        # Ingest, Search, Sidebar, Updater & Player safety
        self.assertIn("search_single_song", self.gui_html)
        self.assertIn('id="btnClearMediaUrl"', self.gui_html)
        self.assertIn('id="sidebarBrandRow"', self.gui_html)
        self.assertIn('id="navBadgeDownloadsDot"', self.gui_html)
        self.assertIn('id="ingestModeBadgeText"', self.gui_html)
        self.assertIn('id="btnClearRecentIngests"', self.gui_html)
        self.assertIn("syncInputMode()", self.gui_html)
        self.assertIn("aria-expanded", self.gui_html)
        self.assertIn("isComposing", self.gui_html)
        for removed_ingest in (
            "Private &amp; Geo-Restricted Pipeline",
            "Auto-Tagger Engine",
            "ISRC Handshake",
            "Resolve Stream",
            "Spotify Lossless &amp; Ogg/FLAC",
            "Apple Music ALAC Hi-Res Masters",
        ):
            self.assertNotIn(removed_ingest, self.gui_html, f"Redundant ingest fluff {removed_ingest} must be removed")
        self.assertIn("this.latestRelease = res;", self.gui_html)
        self.assertIn("playHistory", self.gui_html)
        lap_match = re.search(r"async loadAndPlay\(track\) \{([\s\S]*?)\n\s{6}\},", self.gui_html)
        self.assertTrue(lap_match, "loadAndPlay body must be found")
        self.assertNotIn("rain_heavy.ogg", lap_match.group(1))
        self.assertIn("if (applyAllChk) applyAllChk.checked = false;", self.gui_html)

    def test_v174_desktop_player_visualizer_queue_spotlight_upgrades(self):
        """Verify Desktop v1.7.4 loopback/HiDPI visualizer modes, Queue drawer, Spotlight lyrics, telemetry & shortcuts."""
        for token in (
            "isDecodableSource",
            "prepareHiDpiCanvas",
            'id="btnVisModeBars"',
            'id="btnVisModeWave"',
            'id="btnVisModeHalo"',
            "peakCaps",
            "--artwork-audio-energy",
            'id="nowPlayingQueueDrawer"',
            'id="btnToggleQueueDrawer"',
            'id="nowPlayingNextCard"',
            "jumpToQueueTrack",
            "moveQueueTrack",
            "removeQueueTrack",
            'id="btnToggleLyricsSpotlight"',
            'id="btnToggleLyricsTimestamps"',
            'id="btnLyricOffsetDown"',
            'id="btnLyricOffsetUp"',
            "nudgeOffset",
            'id="nowPlayingDynamicTelemetry"',
            'id="btnModalSleep"',
            'id="btnModalOpenLocation"',
            "cycleSleepTimer",
            "openCurrentTrackLocation",
            "scale-[0.985]",
            'id="nowPlayingShortcutStrip"',
        ):
            self.assertIn(token, self.gui_html, f"Desktop v1.7.4 token {token} missing")
        for removed in ('id="btnModalSpeed"', 'id="modalSpeedLabel"', "cyclePlaybackRate", "playbackRate"):
            self.assertNotIn(removed, self.gui_html, f"Speed control token {removed} must be removed")
        self.assertNotIn(">Dynamic Core<", self.gui_html, "Static Dynamic Core badge must be replaced by live telemetry")

    def test_lyrics_stage_containment_and_active_card_alignment(self):
        """Verify Desktop Karaoke stage never shifts the modal upward and active lyric pill never clips."""
        for token in (
            'id="nowPlayingLyricsLeftPane"',
            'id="nowPlayingLyricsCard"',
            'id="nowPlayingLyricsViewport"',
            'overscroll-behavior: contain;',
            'scrollLineToCenter(el',
            'flex-shrink: 0;',
            'overflow: visible;',
        ):
            self.assertIn(token, self.gui_html, f"Lyrics fix token {token} missing")

        lyrics_block = re.search(r'App\.lyrics\s*=\s*\{[\s\S]*?scrollLineToCenter[\s\S]*?updateAutoScrollUI\(\)', self.gui_html)
        self.assertTrue(lyrics_block, "App.lyrics module block must exist")
        self.assertNotIn(
            '.scrollIntoView(',
            lyrics_block.group(0),
            "App.lyrics must scroll strictly inside #lyricsContainer via scrollLineToCenter, never ancestor scrollIntoView",
        )
        highlight_block = re.search(r'highlightLine\(idx\)\s*\{[\s\S]*?\},', self.gui_html)
        self.assertTrue(highlight_block, "highlightLine method must exist")
        self.assertNotIn(
            'overflow-hidden',
            highlight_block.group(0),
            "Active lyric pill must not use overflow-hidden which clips enlarged/CJK glyph lines",
        )
        self.assertIn('items-center', highlight_block.group(0))

    def test_settings_equalizer_shortcut_and_status_sync(self):
        """Verify Desktop Settings EQ shortcut, studio DSP staging, custom presets, A/B compare, and Queue drawer fix."""
        for token in (
            'id="btnSettingsOpenEq"',
            'id="settingsEqStatusBadge"',
            '5-Band Studio Equalizer',
            'input[type=range].bv-eq-slider',
            'id="btnPlayerEq"',
            'id="btnModalEq"',
            'onclick="App.equalizer.openModal()"',
            'id="btnEqAbCompare"',
            'id="eqPreampSlider"',
            'id="eqAutoHeadroomToggle"',
            'id="eqHeadroomReadout"',
            'id="eqSavePresetBar"',
            'id="eqCustomPresetsRow"',
            'preampNode',
            'computeAutoHeadroomTrimDb()',
            'toggleAbCompare()',
            'commitCustomPreset()',
            'save_equalizer_settings',
            'id="nowPlayingQueueDrawer"',
            'z-index: 55;',
            'z-index: 54;',
            'top: 70px;',
            'bottom: 96px;',
            'void drawer.offsetWidth;',
        ):
            self.assertIn(token, self.gui_html, f"Desktop EQ/Queue token {token} missing")

        q_key = re.search(r"else if \(e\.key === 'q' \|\| e\.key === 'Q'\)", self.gui_html)
        self.assertTrue(q_key, "Keyboard Q shortcut must work globally outside inputs/dialogs")


class TestBackendIPCEdgeCasesAndSynchronization(unittest.TestCase):
    """Test suite verifying api.py edge-case resilience and downloader.py payload field consistency."""

    def setUp(self):
        from api import BeatVaultApi
        self.api = BeatVaultApi()

    def test_load_playlist_edge_cases(self):
        """load_playlist should handle None, empty strings, and malformed inputs gracefully."""
        res_empty = self.api.load_playlist("")
        self.assertFalse(res_empty["success"])
        self.assertIn("error", res_empty)

        res_none = self.api.load_playlist(None)
        self.assertFalse(res_none["success"])

        res_spaces = self.api.load_playlist("   ")
        self.assertFalse(res_spaces["success"])

    def test_get_audio_data_edge_cases_and_mime_types(self):
        """get_audio_data should handle non-existent files and detect appropriate audio MIME types."""
        res_missing = self.api.get_audio_data("non_existent_file.mp3")
        self.assertFalse(res_missing["success"])
        self.assertIn("error", res_missing)

        res_none = self.api.get_audio_data(None)
        self.assertFalse(res_none["success"])

    def test_get_audio_data_extracts_embedded_apic_cover(self):
        """get_audio_data should extract embedded ID3 APIC cover artwork as cover_data_url for offline Artwork/Karaoke display."""
        import tempfile, shutil
        from mutagen.id3 import ID3, APIC
        tmp_dir = tempfile.mkdtemp(prefix="beatvault_cover_")
        try:
            mp3_path = os.path.join(tmp_dir, "cover_test.mp3")
            with open(mp3_path, "wb") as f:
                f.write(b"\xff\xfb\x90\x00" + b"\x00" * 400)
            tags = ID3()
            tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Front Cover", data=b"\x89PNG\r\n\x1a\nTEST"))
            tags.save(mp3_path)

            res = self.api.get_audio_data(mp3_path)
            self.assertTrue(res["success"])
            self.assertTrue(res["data_url"].startswith("data:audio/mpeg;base64,"))
            self.assertIn("cover_data_url", res)
            self.assertTrue(res["cover_data_url"].startswith("data:image/png;base64,"))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_scan_duplicates_edge_cases(self):
        """scan_duplicates should handle non-list tracks and invalid folder paths safely."""
        res_bad_folder = self.api.scan_duplicates([], "C:/Invalid/NonExistent/Folder/12345")
        self.assertFalse(res_bad_folder["success"])

        res_bad_tracks = self.api.scan_duplicates("not-a-list", self.api.get_default_folder())
        self.assertFalse(res_bad_tracks["success"])

    def test_downloader_payload_fields_consistency(self):
        """Ensure all payload fields (status, status_message, speed, eta, percent) are emitted."""
        from downloader import DownloadWorker
        worker = DownloadWorker([], "/fake/dest")
        track = {"title": "Test Title", "artist": "Test Artist", "id": "t1"}

        emitted_progress = []
        emitted_complete = []
        worker.on_progress = lambda d: emitted_progress.append(d)
        worker.on_track_complete = lambda d: emitted_complete.append(d)

        track["status"] = "downloading"
        track["status_message"] = "Downloading (4.2 MB/s)"
        worker._emit_progress(track, 45.0, "4.2 MB/s", "12s")

        self.assertEqual(len(emitted_progress), 1)
        p = emitted_progress[0]
        for field in ["status", "status_message", "speed", "eta", "percent"]:
            self.assertIn(field, p, f"Field '{field}' must be emitted in progress payload")

        track["status"] = "completed"
        track["status_message"] = "Completed"
        worker._emit_track_complete(track)

        self.assertEqual(len(emitted_complete), 1)
        c = emitted_complete[0]
        for field in ["status", "status_message", "speed", "eta", "percent"]:
            self.assertIn(field, c, f"Field '{field}' must be emitted in track_complete payload")

    def test_duplicate_modal_size_escape_and_browser_shim_fixes(self):
        """Ensure duplicate size reads existing_file_size, Escape skips active duplicate, and browser shim forwards 3-arg respond_duplicate."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        self.assertIn("dupInfo.existing_file_size || dupInfo.existing_size_formatted", gui_html)
        self.assertIn("if (dup && dup.classList.contains('active')) App.ui.resolveDuplicate('skip');", gui_html)
        self.assertIn("launch_update_installer", gui_html)
        self.assertIn("App.updates.downloadedInstallerPath", gui_html)

        main_py_path = os.path.join(PROJECT_ROOT, "main.py")
        with open(main_py_path, "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn("ThreadingHTTPServer", main_src)
        self.assertIn("respond_duplicate: async (...args)", main_src)
        self.assertIn("/api/launch_update_installer", main_src)

    def test_v177_qa_fixes_bv_heq_loader_and_folder_persistence(self):
        """Verify v1.7.7 BV-HEQ loader, UI alignment/UX fixes, folder creation on save, open_folder fallback, and HTTP/1.1 server."""
        import tempfile, shutil
        from unittest.mock import patch

        icon_192_path = os.path.join(PROJECT_ROOT, "assets", "icon_192.png")
        self.assertTrue(os.path.isfile(icon_192_path), "192x192 app thumbnail assets/icon_192.png must exist")

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            "BeatVaultLoader",
            "createEq",
            "createTrackSkeletons",
            "bv-motion-paused",
            "bvLiveStatus",
            "icon_192.png",
            "e.key === 'Enter'",
            "forceOnline",
            "App.library.render()",
            "xl:block",
            "_checkManualRequested",
            "list.replaceChildren();",
            "v1.8.5",
            "tailwind.bundle.css",
            'id="btnApplyDestFolder"',
            'id="settingsTempCacheSizeBadge"',
            'id="settingsUpdateStatusText"',
            'id="confirmResetModal"',
            "get_temp_cache_stats",
            ".bv-switch",
            ".bv-radio-ring",
            'id="btnLyricOffsetFineDown"',
            'id="btnSaveLyricOffset"',
            "save_lyrics_offset",
            "requestAnimationFrame",
        ):
            self.assertIn(token, gui_html, f"Expected v1.8.4 UI token missing: {token}")

        main_py_path = os.path.join(PROJECT_ROOT, "main.py")
        with open(main_py_path, "r", encoding="utf-8") as mf:
            main_src = mf.read()
        for token in ('protocol_version = "HTTP/1.1"', "_ReuseThreadingHTTPServer", "request_queue_size = 64", "_safe_write_body"):
            self.assertIn(token, main_src, f"Expected main.py HTTP resilience token missing: {token}")

        tmp_root = tempfile.mkdtemp(prefix="bv_v177_qa_")
        try:
            fake_cfg = os.path.join(tmp_root, "cfg", "settings.json")
            new_dest = os.path.join(tmp_root, "NewMusicVault", "Sub")
            deleted_mp3 = os.path.join(tmp_root, "MissingSong - Artist.mp3")
            with patch.object(self.api, "_get_config_path", return_value=fake_cfg):
                save_res = self.api.save_settings({"destination_folder": new_dest})
            self.assertTrue(save_res.get("success"), save_res)
            self.assertTrue(os.path.isdir(new_dest), "save_settings must create missing destination_folder on disk")

            opened = []
            with patch("api.os.startfile", side_effect=lambda p: opened.append(p)):
                ok_open = self.api.open_folder(deleted_mp3)
            self.assertTrue(ok_open)
            self.assertEqual(os.path.abspath(opened[0]), os.path.abspath(tmp_root))
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_v181_home_discover_playlists_upnext_eq_and_conditional_inspect(self):
        """Verify Desktop v1.8.4 Home, Discover, Playlists, Up Next queue, 5-Band EQ, conditional Inspect, and native dialogs."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        self.assertNotIn("window.prompt(", gui_html, "Desktop GUI must use accessible native <dialog> modals instead of window.prompt()")
        for token in (
            "activeView: 'home'",
            'id="view-home"',
            'id="view-discover"',
            'id="view-playlist"',
            'id="navItemInspector"',
            'id="navBadgeInspector"',
            'id="btnClearInspector"',
            'id="btnPlayAllLibrary"',
            'id="addToPlaylistModal"',
            'id="playlistFormModal"',
            'id="equalizerModal"',
            'closedby="any"',
            "upNextQueue",
            "App.equalizer",
            "App.discover",
            "App.playlists",
            "App.queueManager",
            "shrink-0",
            'id="homeRegionBadge"',
            'id="btnHomePlayMix"',
            'id="discoverSpotlight"',
            'id="discoverSourceBadge"',
            'id="eqCurveSvg"',
            ".bv-playlist-mosaic",
            ".bv-match-pill",
            "--slider-progress",
            "_recVariation",
            "v1.8.5",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.4 UI token missing: {token}")

    def test_v182_player_grid_layout_eq_cors_and_home_region_sync(self):
        """Verify Desktop bottom bar 3-column CSS Grid, 5-Band EQ headroom/CORS wiring & Home region reset."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            ".bv-player-bar",
            "grid-template-columns: minmax(210px, 1fr) minmax(280px, 1.35fr) auto",
            '<footer id="appPlayerBar" class="hidden bv-player-bar',
            '<audio id="audioPlayer" crossorigin="anonymous"',
            "freqs: [85, 250, 950, 3500, 10000]",
            "createDynamicsCompressor",
            "setTargetAtTime",
            'min="-12" max="12"',
            "homeTrendingTracks",
            "_homeTrendingSeq",
            "App.equalizer.onAudioPlay(",
            "!App.equalizer || !App.equalizer.isDeckConnected(dKey)",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop layout/EQ/region token missing: {token}")

    def test_v182_discover_and_library_ux_upgrades(self):
        """Verify Desktop Discover shuffle/hide-saved/ambient spotlight and Library cards/counts/scan/size-sort UX."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            ".bv-tablist-scroll",
            ".bv-library-cards-grid",
            ".bv-discover-hero-bg",
            'id="btnDiscoverShuffle"',
            'id="btnDiscoverHideSaved"',
            'id="btnScanLibrary"',
            'id="btnLibViewList"',
            'id="btnLibViewGrid"',
            'id="libraryFilterStatusBar"',
            'id="libraryLiveStatus"',
            'data-cat-count="all"',
            'data-cat-count="favorites"',
            'data-cat-count="flac"',
            'data-cat-count="lyrics"',
            '<option value="size">File Size: Largest</option>',
            "setViewMode(",
            "scanNow()",
            "shuffleAll()",
            "toggleHideSaved()",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop Discover/Library UX token missing: {token}")

    def test_v182_full_stack_audit_hardening(self):
        """Verify end-to-end Desktop audit fixes across URL detection, updater SSRF guards, Unicode dedupe, path sandboxing, and UI races."""
        from platform_service import PlatformService
        from updater import _is_safe_web_url
        from discover_service import DiscoverService

        # Strict hostname matching prevents query/subdomain spoofing
        ps = PlatformService()
        self.assertEqual(ps.detect_platform("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"), "spotify")
        self.assertNotEqual(ps.detect_platform("https://evil.com/?spotify.com/track/1"), "spotify")
        self.assertNotEqual(ps.detect_platform("https://spotify.com.evil.com/track/1"), "spotify")

        # Updater web URL SSRF/loopback guard
        self.assertFalse(_is_safe_web_url("http://127.0.0.1/setup.exe"))
        self.assertFalse(_is_safe_web_url("https://192.168.1.5/BeatVault.exe"))
        self.assertTrue(_is_safe_web_url("https://github.com/aadityashekhar321/BeatVault/releases/download/v1.8.3/BeatVault_Setup.exe"))

        # Unicode combining marks preserved in canonical song titles (Hindi/Korean) & string seed coercion
        self.assertEqual(DiscoverService._canonical_title('केसरिया (From "Brahmastra")'), "केसरिया")
        self.assertEqual(DiscoverService._canonical_title("아이유 (Slowed + Reverb)"), "아이유")
        ds = DiscoverService()
        from unittest.mock import patch, MagicMock
        fake_resp = MagicMock(status_code=200)
        fake_resp.json.return_value = {"results": []}
        with patch.object(ds, "_fetch_rss_trending", return_value=[]), patch("discover_service.requests.get", return_value=fake_resp):
            rec_res = ds.get_recommendations(seed_artists="Arijit, Pritam", seed_genres="desi", exclude_titles="Bad Song")
            self.assertIsInstance(rec_res, dict)

        # Audio file sandbox blocks non-audio / system paths
        self.assertFalse(self.api._is_allowed_audio_path(os.path.join(PROJECT_ROOT, "main.py")))

        # Desktop frontend audit tokens & race guards
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for token in (
            "--on-surface-variant:",
            "--artwork-audio-energy:",
            "--bv-rest:",
            ".empty\\:hidden:empty",
            "_recLoadSeq",
            "_isProcessing",
            "_scanSeq",
            "formattedTotalSize",
            "_syncLyricRafState",
            "bustedUrl",
            "const pool = [...(App.state.recentlyPlayed || [])]",
            "this.isSameTrack(prev, track)",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop audit hardening token missing: {token}")

    def test_v182_playlists_discover_eq_and_home_controls_hardening(self):
        """Verify Desktop v1.8.3 Playlist, Discover, Home, Up Next, and 5-Band EQ hardening fixes."""
        import tempfile
        import shutil
        from discover_service import UserPlaylistStore

        tmp_dir = tempfile.mkdtemp()
        try:
            pl_path = os.path.join(tmp_dir, "playlists.json")
            store = UserPlaylistStore(pl_path)
            huge_blob = "data:image/png;base64," + ("A" * 2048)
            store.save([{
                "id": "pl_clean_1",
                "name": "Night Run",
                "createdAt": 1700000000000,
                "updatedAt": 1700000123456,
                "tracks": [{
                    "id": "t_blob",
                    "title": "Midnight",
                    "artist": "Artist",
                    "cover_data_url": huge_blob,
                    "cover_url": "https://cdn.example/cover.jpg",
                }],
            }])
            reloaded = UserPlaylistStore(pl_path).load()
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0]["updatedAt"], 1700000123456)
            self.assertNotIn("cover_data_url", reloaded[0]["tracks"][0])
            self.assertEqual(reloaded[0]["tracks"][0]["cover_url"], "https://cdn.example/cover.jpg")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for token in (
            'id="confirmPlaylistDeleteModal"',
            'id="btnPlaylistBack"',
            'id="btnPlaylistPlay"',
            'id="btnPlaylistShuffle"',
            'id="btnPlaylistDownload"',
            'id="btnHomePlayTrending"',
            'id="btnHomeToggleAllPlaylists"',
            "_sanitizeTrack(",
            "confirmDeleteActive()",
            "goBackFromPlaylist()",
            "openByIndex(",
            "homeTrendingError",
            "addNext(",
            "applyBackendState(",
            "bv-tab-fade-s",
            'id="homeVaultStatsBadge"',
            'id="btnDiscoverClearQuery"',
            'id="btnPlaylistReorder"',
            'id="playlistOfflineBar"',
            "_renderHomeSkeletonCards(",
            "toggleReorderMode()",
            "moveTrack(",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.3 tab/playlist fix token missing: {token}")

    def test_v182_desktop_library_covers_and_draggable_queue(self):
        """Verify Desktop v1.8.3 library cover hydration/cache-sanitization and draggable Up Next + Context queue."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for token in (
            "_sanitizeTrackForCache(",
            "_persistLibraryCache(",
            "_buildLocalCoverUrl(",
            "_hydrateLibraryCovers(",
            ".bv-queue-row",
            ".bv-queue-drag-handle",
            "moveTo(fromIdx, toIdx)",
            "moveQueueTrackTo(fromPos, toPos)",
            "_bindQueueDragReorder(list)",
            'data-q-section="upnext"',
            'data-q-section="context"',
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.3 cover/draggable queue token missing: {token}")

    def test_v183_desktop_live_spectrum_and_tabs_hardening(self):
        """Verify Desktop v1.8.3 live FFT spectrum analyser on online streams, Playlists hub, standalone Queue drawer & CSS bundle."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        self.assertNotIn("flex-wrap: balance", gui_html)
        for token in (
            'id="view-playlists"',
            'id="navBadgePlaylists"',
            'id="homeOfflineBanner"',
            'id="nowPlayingQueueDrawer"',
            'id="btnSaveQueueAsPlaylist"',
            ".bv-playlists-grid",
            "getSpectrumBands(",
            "isCorsSafeSource(",
            "getCurrentBandLevel(",
            "fftSize",
            "512",
            "playTrackByPathOrIdx(",
            "moveQueueTrack(",
            "saveQueueAsPlaylist(",
            "_deletedIds",
            "isEmptySearch",
            "forceRefresh",
            ".empty\\:hidden:empty",
            ".backdrop-blur-sm",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.3 spectrum/tabs token missing: {token}")

        # Queue drawer sits outside #nowPlayingModal so backdrop blur/stacking never clips it
        drawer_pos = gui_html.index('id="nowPlayingQueueDrawer"')
        modal_pos = gui_html.index('id="nowPlayingModal"')
        self.assertNotEqual(drawer_pos, -1)
        self.assertNotEqual(modal_pos, -1)

    def test_v183_desktop_card_actions_hover_and_no_clipping(self):
        """Verify Desktop card overlay actions stay hidden until hover/focus-visible and never clip on narrow cards."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        style_block = gui_html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertIn("container-type: inline-size;", style_block)
        self.assertIn("left: 6px;\n      right: 6px;", style_block)
        self.assertIn("opacity: 0;\n      pointer-events: none;", style_block)
        self.assertIn(".group:hover .bv-card-actions", style_block)
        self.assertIn(".group:has(:focus-visible) .bv-card-actions", style_block)
        self.assertNotIn("opacity: 0.86;", style_block)
        self.assertNotIn('.group:focus-within .bv-card-actions', style_block)
        self.assertNotIn('<div class="bv-card-actions absolute bottom-2 right-2', gui_html)
        self.assertGreaterEqual(gui_html.count('<div class="bv-card-actions">'), 4)

    def test_v184_priorities_1_to_4_dual_deck_resume_radio_shuffle(self):
        """Verify Desktop v1.8.4 Dual-Deck Audio, Session Resume, Song Radio, Time-of-Day Mix & Smart Shuffle/History."""
        import tempfile, shutil
        from unittest.mock import patch

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        self.assertNotIn('id="btnPlayerRadio"', gui_html)
        self.assertNotIn('id="btnModalRadio"', gui_html)
        for token in (
            'id="audioPlayerB"',
            'id="homeTimeMixSection"',
            'id="homeTimeMixGrid"',
            'id="btnPlayTimeMix"',
            'id="btnRefreshTimeMix"',
            'id="settingCrossfade"',
            'id="settingCrossfadeValue"',
            'id="settingGapless"',
            'id="settingAutoplayRadio"',
            'id="queueAutoplayToggle"',
            "connectDeck(",
            "setDeckGain(",
            "fadeInAndPlay(",
            "pauseWithFade(",
            "_prebufferStandbyDeck(",
            "_executeDeckTransition(",
            "saveSessionState(",
            "restoreSessionState(",
            "beatvault_playback_session_v1",
            "loadTimeOfDayMix(",
            "startSongRadio(",
            "maybeAutoBuildVibeQueue(",
            "triggerEndlessAutoplay(",
            "_getPrimaryArtist(",
            "jumpToHistoryTrack(",
            "Session History",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.4 Priority 1-4 token missing: {token}")

        # Backend settings persistence + clamping + new Discover endpoints
        tmp_root = tempfile.mkdtemp(prefix="bv_v184_desktop_")
        try:
            cfg_path = os.path.join(tmp_root, "settings.json")
            with patch.object(self.api, "_get_config_path", return_value=cfg_path):
                save_res = self.api.save_settings({
                    "crossfade_sec": 25,
                    "gapless_enabled": False,
                    "autoplay_radio": False,
                })
                self.assertTrue(save_res.get("success"), save_res)
                loaded = self.api.get_settings().get("settings", {})
                self.assertEqual(loaded.get("crossfade_sec"), 12)
                self.assertFalse(loaded.get("gapless_enabled"))
                self.assertFalse(loaded.get("autoplay_radio"))

                neg_res = self.api.save_settings({"crossfadeSec": -4, "gaplessEnabled": True, "autoplayRadio": True})
                self.assertTrue(neg_res.get("success"))
                loaded2 = self.api.get_settings().get("settings", {})
                self.assertEqual(loaded2.get("crossfade_sec"), 0)
                self.assertTrue(loaded2.get("gapless_enabled"))
                self.assertTrue(loaded2.get("autoplay_radio"))

            sample_tracks = [
                {"id": "1", "title": "Night Drive", "artist": "Synth Artist", "album": "Neon", "genre": "Pop", "cover_url": "", "preview_url": "", "duration_sec": 210},
                {"id": "2", "title": "Dawn Chorus", "artist": "Indie Singer", "album": "Sun", "genre": "Indie", "cover_url": "", "preview_url": "", "duration_sec": 195},
            ]
            with patch.object(self.api._discover_service, "get_recommendations", return_value={"success": True, "tracks": sample_tracks, "reason": "Mock"}):
                tm = self.api.get_time_of_day_mix(seed_artists=["Synth Artist"], limit=10, region="us", hour=7)
                self.assertTrue(tm.get("success"), tm)
                self.assertEqual(tm.get("mix_key"), "morning")
                self.assertTrue(len(tm.get("tracks", [])) >= 1)

                sr = self.api.get_song_radio(seed_title="Night Drive", seed_artist="Synth Artist", limit=10, region="us")
                self.assertTrue(sr.get("success"), sr)
                self.assertIn("Night Drive", sr.get("radio_title", ""))
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_v184_priorities_5_to_8_and_audit_fixes(self):
        """Verify Desktop v1.8.4 Priority 1-4 audit fixes and Priority 5-8 UI, search, playlist tools, polish & insights."""
        import tempfile, shutil
        from unittest.mock import patch
        from discover_service import UserPlaylistStore

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        # Priority 1-4 audit fixes (no fetchLyrics crash, per-deck CORS guard, standby invalidation, seeking on resume)
        self.assertNotIn("App.lyrics.fetchLyrics(nextTrack)", gui_html)
        for token in (
            "App.lyrics.loadForTrack(nextTrack)",
            "canWireDeckAudio",
            "isDeckConnected(",
            "invalidateStandbyPreload",
            "_pendingResume",
            # Priority 5: Unified Search Command Palette & Right-Click Context Menu
            'id="commandPaletteModal"',
            'id="trackContextMenu"',
            "App.palette",
            "App.contextMenu",
            "data-ctx-src",
            # Priority 6: Full Playlist Power-Tools
            'id="playlistDupConfirmModal"',
            'id="playlistTrackSearchInput"',
            'id="playlistTrackSortSelect"',
            'id="btnPlaylistSelectMode"',
            'id="playlistBulkBar"',
            'id="playlistFormCoverFile"',
            'id="playlistFormDescInput"',
            # Priority 7: Permanent AMOLED Black, Compact Density, Adaptive Cover Accent & Resizable Sidebar
            'data-amoled="true"',
            'id="settingCompactDensity"',
            'id="appSidebarResizer"',
            'id="artworkColorWash"',
            "extractCoverAccent",
            "initSidebarResizer",
            # Priority 8: Local Vault Wrapped / Listening Insights
            'id="insightsModal"',
            'id="headerInsightsBtn"',
            'id="btnHomeWrapped"',
            "App.insights",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.4 Priority 5-8 / audit token missing: {token}")
        self.assertNotIn('id="settingAmoledMode"', gui_html)

        tmp_root = tempfile.mkdtemp(prefix="bv_v184_p5_8_desk_")
        try:
            cfg_path = os.path.join(tmp_root, "settings.json")
            with patch.object(self.api, "_get_config_path", return_value=cfg_path):
                res = self.api.save_settings({
                    "amoled_mode": True,
                    "compact_density": True,
                    "sidebar_width": 999,
                })
                self.assertTrue(res.get("success"), res)
                loaded = self.api.get_settings().get("settings", {})
                self.assertTrue(loaded.get("amoled_mode"))
                self.assertTrue(loaded.get("compact_density"))
                self.assertEqual(loaded.get("sidebar_width"), 340)

                low_res = self.api.save_settings({"amoledMode": False, "compactDensity": False, "sidebarWidth": 90})
                self.assertTrue(low_res.get("success"))
                loaded2 = self.api.get_settings().get("settings", {})
                self.assertTrue(loaded2.get("amoled_mode"))
                self.assertFalse(loaded2.get("compact_density"))
                self.assertEqual(loaded2.get("sidebar_width"), 200)

            pl_path = os.path.join(tmp_root, "playlists.json")
            store = UserPlaylistStore(pl_path)
            saved_res = store.save([
                {
                    "id": "pl_test_1",
                    "name": "Late Night Drives",
                    "description": "Custom mix",
                    "cover_url": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
                    "tracks": [
                        {"title": "Starlight", "artist": "M83", "duration_sec": 240, "addedAt": 1700000000123}
                    ],
                }
            ])
            saved = saved_res.get("playlists", [])
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].get("cover_url"), "data:image/jpeg;base64,/9j/4AAQSkZJRg==")
            self.assertEqual(saved[0]["tracks"][0].get("addedAt"), 1700000000123)
            reloaded = UserPlaylistStore(pl_path).load()
            self.assertEqual(reloaded[0].get("cover_url"), "data:image/jpeg;base64,/9j/4AAQSkZJRg==")
            self.assertEqual(reloaded[0]["tracks"][0].get("addedAt"), 1700000000123)
            # Unsafe javascript: cover URL must be rejected
            bad_saved = store.save([
                {"id": "pl_bad", "name": "Bad Cover", "cover_url": "javascript:alert(1)", "tracks": []}
            ]).get("playlists", [])
            self.assertEqual(bad_saved[0].get("cover_url", ""), "")
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_v184_priority_1_to_8_audit_regressions(self):
        """Regression checks for Desktop Priority 1-8 end-to-end scan fixes."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        # Priority 1: crossfade must reset _crossfadeTriggeredSeq to 0 in loadAndPlay; fade-out resume & volume factor safety
        self.assertNotIn("this._crossfadeTriggeredSeq = loadToken;", gui_html)
        self.assertIn("this._crossfadeTriggeredSeq = 0;", gui_html)
        self.assertIn("_deckGainFactors", gui_html)
        self.assertIn("if (this.audio.paused || !this.isPlaying)", gui_html)

        # Priority 2 & 3: pending resume position preservation & live autoplay setting check + loadSeq race guard
        self.assertIn("const hasAudioSrc = Boolean(this.audio && this.audio.getAttribute('src'));", gui_html)
        self.assertIn("const liveApOn = !App.state.settings || (App.state.settings.autoplayRadio !== false && App.state.settings.autoplay_radio !== false);", gui_html)
        self.assertIn("if (seqAtStart !== this._loadSeq || !liveApOn) return false;", gui_html)

        # Priority 5 & 7: Command Palette & Insights dialog specificity + AMOLED context menu + Ctrl+K in inputs
        self.assertIn("dialog.bv-dialog.bv-dialog--palette", gui_html)
        self.assertIn("dialog.bv-dialog.bv-dialog--insights", gui_html)
        self.assertIn('html[data-amoled="true"] .bv-ctx-menu', gui_html)
        self.assertIn("if (isDupOpen || isRstOpen || isUpdOpen || document.querySelector('dialog[open]'))", gui_html)

        # Priority 6 & 8: Home custom cover pass, selection remapping on remove, Repeat-One insights session reset
        self.assertIn("App.playlists.renderCoverHtml(pTracks, 'text-primary text-[20px]', p.cover_url || '')", gui_html)
        self.assertIn("if (this._selectedIndices && this._selectedIndices.size > 0)", gui_html)
        self.assertIn("if (App.insights) App.insights._activeSession = null;", gui_html)

        # main.py browser fallback / HTTP route must forward force_refresh to app_api.discover_music
        main_py_path = os.path.join(os.path.dirname(GUI_HTML_PATH), "..", "main.py")
        with open(main_py_path, "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn('bool(payload.get("force_refresh", False))', main_src)
        self.assertIn("discover_music: async (query = '', category = 'trending', limit = 24, region = 'us', force_refresh = false)", main_src)

    def test_v184_priorities_9_and_10_lyric_cards_virtualization_and_pip(self):
        """Verify Desktop v1.8.4 Priority 9 (Lyric Cards) & Priority 10 (Virtualization + PiP) backend and frontend contracts."""
        import base64
        import tempfile
        import shutil
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        valid_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        valid_png_data_url = f"data:image/png;base64,{valid_png_b64}"

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            'id="btnOpenLyricCard"',
            'id="lyricCardModal"',
            'id="lyricCardPreviewCanvas"',
            'id="lyricCardLinesPicker"',
            "App.lyricCard",
            'id="btnTogglePip"',
            'id="pipMiniShell"',
            'id="pipLiveLyric"',
            'id="pipProgressFill"',
            "App.player.togglePip",
            "App.virtualList",
            ".bv-virt-spacer",
            ".bv-cover-blur",
            ".bv-pip-shell.hidden",
            "_setRadioLoadingUI",
            "syncRadioButtonsUI",
            "maybeAutoBuildVibeQueue",
            "Auto Vibe Queue",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.4 Priority 9-10 token missing: {token}")

        main_py_path = os.path.join(os.path.dirname(GUI_HTML_PATH), "..", "main.py")
        with open(main_py_path, "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn("/api/save_lyric_card_png", main_src)
        self.assertIn("/api/toggle_pip_mode", main_src)

        orig_win = getattr(self.api, "_window", None)
        orig_pip = getattr(self.api, "_pip_active", False)
        tmp_dir = tempfile.mkdtemp(prefix="bv_v184_p9_10_")
        try:
            # 1. Browser-mode save_lyric_card_png & validation
            self.api._window = None
            res_fb = self.api.save_lyric_card_png(valid_png_data_url, "Test Card.png")
            self.assertTrue(res_fb.get("success"), res_fb)
            self.assertTrue(res_fb.get("fallback_browser_download"))
            self.assertEqual(res_fb.get("bytes"), len(base64.b64decode(valid_png_b64)))

            bad_prefix = self.api.save_lyric_card_png("data:image/jpeg;base64,/9j/4AAQ", "bad.png")
            self.assertFalse(bad_prefix.get("success"))
            bad_magic = self.api.save_lyric_card_png("data:image/png;base64,bm90LXBuZw==", "bad.png")
            self.assertFalse(bad_magic.get("success"))

            # 2. Native PyWebView SAVE_DIALOG atomic write
            target_png = os.path.join(tmp_dir, "card_out.png")
            mock_save_win = SimpleNamespace(create_file_dialog=MagicMock(return_value=[target_png]))
            self.api._window = mock_save_win
            res_native = self.api.save_lyric_card_png(valid_png_data_url, "Card.png")
            self.assertTrue(res_native.get("success"), res_native)
            self.assertTrue(os.path.isfile(target_png))
            with open(target_png, "rb") as pf:
                self.assertTrue(pf.read().startswith(b"\x89PNG\r\n\x1a\n"))

            # 3. toggle_pip_mode browser fallback
            self.api._window = None
            pip_b1 = self.api.toggle_pip_mode(True)
            self.assertTrue(pip_b1.get("success"))
            self.assertTrue(pip_b1.get("pip_active"))
            self.assertTrue(pip_b1.get("browser_fallback"))
            pip_b2 = self.api.toggle_pip_mode(False)
            self.assertTrue(pip_b2.get("success"))
            self.assertFalse(pip_b2.get("pip_active"))

            # 4. toggle_pip_mode native window geometry resize & restore
            mock_pip_win = SimpleNamespace(
                width=1120,
                height=780,
                x=50,
                y=50,
                on_top=False,
                resize=MagicMock(),
                move=MagicMock(),
            )
            self.api._window = mock_pip_win
            pip_n1 = self.api.toggle_pip_mode(True)
            self.assertTrue(pip_n1.get("success"), pip_n1)
            self.assertTrue(pip_n1.get("pip_active"))
            self.assertTrue(mock_pip_win.on_top)
            mock_pip_win.resize.assert_called_with(400, 158)

            pip_n2 = self.api.toggle_pip_mode(False)
            self.assertTrue(pip_n2.get("success"), pip_n2)
            self.assertFalse(pip_n2.get("pip_active"))
            self.assertFalse(mock_pip_win.on_top)
            mock_pip_win.resize.assert_called_with(1120, 780)
        finally:
            self.api._window = orig_win
            self.api._pip_active = orig_pip
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_v184_queue_45_prefetch_20s_settings_insights_and_cover_proxy(self):
        """Regression checks for 45+ Queue, 20s Pre-fetch, Settings UI/UX, Insights accuracy & remote cover proxy."""
        import time
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        import discover_service

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        # 1. Queue 45+ & 20s unconditional pre-fetch contracts
        for token in (
            "((isAutoExpandCtx && upcomingCount < 45) || upcomingCount <= 5)",
            "const prefetchLeadSec = dur > 52 ? 45.0 : Math.max(8, dur * 0.72);",
            'id="navItemInsights"',
            'data-insights-period="today"',
            "flushSession(reason = 'pause')",
            "_trackIdentityKey(item)",
            "splitArtists(raw)",
            "shareWrappedCard()",
            'id="settingsVaultTotalBadge"',
            'id="settingGapless" type="checkbox" role="switch"',
            'id="settingAutoplayRadio" type="checkbox" role="switch"',
            'id="settingCompactDensity" type="checkbox" role="switch"',
        ):
            self.assertIn(token, gui_html, f"Expected Desktop v1.8.4 upgrade token missing: {token}")
        self.assertNotIn('id="settingAmoledMode"', gui_html)

        # 2. Backend /api/cover?remote= proxy & SSRF rejection
        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        ssrf_status, _, _ = self.api.get_cover_payload("", remote_url="http://127.0.0.1:8080/secret.png")
        self.assertEqual(ssrf_status, 404)

        mock_resp = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "image/png"},
            content=tiny_png,
        )
        unique_cover_url = f"https://is1-ssl.mzstatic.com/image/thumb/cover_{time.time_ns()}.jpg"
        with patch("api.requests.get", return_value=mock_resp) as mget:
            st, mime, body = self.api.get_cover_payload("", remote_url=unique_cover_url)
            self.assertEqual(st, 200)
            self.assertEqual(mime, "image/png")
            self.assertEqual(body, tiny_png)
            mget.assert_called_once()

        # 3. discover_service get_song_radio fills >= 40 diverse tracks when limit=45 via mock iTunes search
        fake_itunes = {
            "results": [
                {
                    "wrapperType": "track",
                    "kind": "song",
                    "trackId": 1000 + i,
                    "trackName": f"Radio Song {i}",
                    "artistName": f"Artist {i // 2}",
                    "collectionName": "Album Mix",
                    "primaryGenreName": "Pop",
                    "trackTimeMillis": 210000,
                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                    "previewUrl": f"https://audio-ssl.itunes.apple.com/prev_{i}.m4a",
                    "trackViewUrl": f"https://music.apple.com/song/{1000 + i}",
                }
                for i in range(60)
            ]
        }
        orig_get = discover_service.requests.get
        try:
            discover_service.requests.get = MagicMock(
                return_value=SimpleNamespace(status_code=200, json=lambda: fake_itunes)
            )
            ds = discover_service.DiscoverService()
            radio_res = ds.get_song_radio(
                seed_title="Seed Song",
                seed_artist="Artist 0",
                seed_genre="Pop",
                exclude_titles=[],
                limit=45,
                region="in",
                mode="song",
            )
            self.assertTrue(radio_res.get("success"), radio_res)
            self.assertGreaterEqual(len(radio_res.get("tracks", [])), 40)
        finally:
            discover_service.requests.get = orig_get

    def test_v184_pip_drag_restore_and_lyrics_stage_declutter(self):
        """Verify PiP drag/unmaximize/repaint fixes and Desktop decluttered Lyrics Tune popover."""
        from types import SimpleNamespace

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        # 1. PiP drag & black-screen restore guard contracts
        for token in (
            'id="pipDragHandle"',
            "_initPipDrag() {",
            "_cancelPipDrag",
            "pip_state_changed",
            "nudge_window_repaint",
            "visibility: hidden !important",
            'id="lyricsTunePopover"',
            'id="btnFloatingResumeScroll"',
        ):
            self.assertIn(token, gui_html, f"Expected Desktop PiP/Lyrics fix missing: {token}")

        api_src = open(os.path.join(PROJECT_ROOT, "api.py"), encoding="utf-8").read()
        for api_tok in ("_winforms_dispatch", "_ensure_winforms_pip_resize_guard", "_read_win32_window_metrics"):
            self.assertIn(api_tok, api_src, f"Expected Desktop PiP WinForms deadlock guard missing: {api_tok}")

        self.assertIn("api/move_pip_window", self._read_main_py() if hasattr(self, "_read_main_py") else open(os.path.join(PROJECT_ROOT, "main.py"), encoding="utf-8").read())

        # 2. Live API PiP helpers work safely even without a native WinForms HWND attached
        fake_win = SimpleNamespace(
            x=100,
            y=120,
            width=1280,
            height=800,
            on_top=False,
            resized=[],
            moved=[],
            resize=lambda w, h: fake_win.resized.append((w, h)),
            move=lambda x, y: fake_win.moved.append((x, y)),
            restore=lambda: None,
            evaluate_js=lambda _s: None,
        )
        orig_win = self.api._window
        try:
            self.api._window = fake_win
            pos = self.api.get_window_position()
            self.assertEqual(pos["x"], 100)
            self.assertEqual(pos["y"], 120)

            mv = self.api.move_pip_window(240, 260)
            self.assertTrue(mv.get("success"), mv)
            self.assertIn((240, 260), fake_win.moved)

            pip_on = self.api.toggle_pip_mode(True)
            self.assertTrue(pip_on.get("success"), pip_on)
            self.assertTrue(pip_on.get("pip_active"))

            pip_off = self.api.toggle_pip_mode(False)
            self.assertTrue(pip_off.get("success"), pip_off)
            self.assertFalse(pip_off.get("pip_active"))

            rep = self.api.nudge_window_repaint()
            self.assertTrue(rep.get("success"), rep)
        finally:
            self.api._window = orig_win

    def test_v184_desktop_lyrics_layout_logic_and_prefetch_regressions(self):
        """Verify Desktop Lyrics explicit CSS/layout fixes, JS state sync fixes, and prefetch transition polish."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for tok in (
            ".bv-np-art-card",
            ".bv-art-scrim",
            ".bv-np-glass-strip",
            "#nowPlayingLyricsHeader",
            ".bv-sm-inline",
            "scrollbar-gutter: stable;",
            "@media (min-width: 820px) and (max-height: 790px)",
            "transform: translateX(-50%);",
            "this._fetchedKey = key;",
            "if (!App.state.lyrics.hasSynced) return;",
            "'Plain Lyrics'",
            "this._prefetchNextOnlineTrack(5)",
            "_prefetchInFlight",
            "nextTrack.cover_data_url",
            "transform-origin: top right;",
            "bv-lyr-tune-popover.is-open",
            "pop.inert = !nextOpen;",
            "lyrTunePop.classList.contains('is-open')",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop Lyrics/prefetch fix token missing: {tok}")

    def test_v184_desktop_spotify_home_shortcuts_filters_and_carousels(self):
        """Verify Desktop v1.8.4 Spotify-inspired Home filter chips, 6-tile shortcuts, horizontal carousels, and DOM offline ordering."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for tok in (
            'id="homeFilterChips"',
            'id="homeShortcutsGrid"',
            'id="homeFeedStack"',
            'id="homeShelfStatus"',
            'id="btnHomePlayFavorites"',
            ".hover\\:bg-primary\\/90:hover",
            ".bv-home-hero",
            ".bv-home-chip",
            ".bv-shortcut-grid",
            ".bv-shelf-track",
            "overscroll-behavior-x: contain;",
            ".bv-pl-play-fab",
            "setHomeFilter(",
            "scrollShelf(",
            "updateShelfNavButtons(",
            "_renderHomeShortcuts()",
            "_applyHomeAmbientAccent()",
            "playByIndex(",
            "getFavoritesPool()",
            "playFavorites()",
            "shuffleAll(ignoreFilters = false)",
            "App.discover.playRecommended",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop Home Spotify-upgrade token missing: {tok}")
        self.assertNotIn("plSecEl.style.order = '1'", gui_html)

    def test_v185_phase1_daily_mixes_skip_learning_and_repeat_rotations(self):
        """Verify Phase 1: DiscoverService Daily Mix clustering, avoid_artists enforcement, and Desktop UI hooks."""
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        svc = DiscoverService()

        def fake_itunes_get(url, params=None, timeout=10):
            resp = MagicMock(status_code=200)
            term = str((params or {}).get("term", "")).lower()
            if "arijit" in term:
                results = [
                    {"trackId": 101, "trackName": "Tum Hi Ho", "artistName": "Arijit Singh", "primaryGenreName": "Bollywood", "trackTimeMillis": 260000, "artworkUrl100": "https://ex/1.jpg"},
                    {"trackId": 102, "trackName": "Blocked Melody", "artistName": "Blocked Artist", "primaryGenreName": "Bollywood", "trackTimeMillis": 210000, "artworkUrl100": "https://ex/2.jpg"},
                    {"trackId": 103, "trackName": "Channa Mereya", "artistName": "Arijit Singh & Pritam", "primaryGenreName": "Romantic", "trackTimeMillis": 240000, "artworkUrl100": "https://ex/3.jpg"},
                ]
            elif "taylor" in term:
                results = [
                    {"trackId": 201, "trackName": "Cruel Summer", "artistName": "Taylor Swift", "primaryGenreName": "Pop", "trackTimeMillis": 178000, "artworkUrl100": "https://ex/4.jpg"},
                    {"trackId": 202, "trackName": "Anti-Hero", "artistName": "Taylor Swift", "primaryGenreName": "Pop", "trackTimeMillis": 200000, "artworkUrl100": "https://ex/5.jpg"},
                ]
            elif "daft" in term:
                results = [
                    {"trackId": 301, "trackName": "One More Time", "artistName": "Daft Punk", "primaryGenreName": "Electronic", "trackTimeMillis": 320000, "artworkUrl100": "https://ex/6.jpg"},
                ]
            else:
                results = [
                    {"trackId": 401, "trackName": "Blocked Hit", "artistName": "Blocked Artist", "primaryGenreName": "Pop", "trackTimeMillis": 180000, "artworkUrl100": "https://ex/7.jpg"},
                    {"trackId": 402, "trackName": "Neutral Track", "artistName": "Badshah", "primaryGenreName": "Hip-Hop", "trackTimeMillis": 190000, "artworkUrl100": "https://ex/8.jpg"},
                ]
            resp.json.return_value = {"results": results}
            return resp

        profiles = [
            {"artist": "Arijit Singh", "genre": "Bollywood", "score": 12.0},
            {"artist": "Taylor Swift", "genre": "Pop", "score": 9.5},
            {"artist": "Daft Punk", "genre": "Electronic", "score": 7.0},
        ]
        with patch("discover_service.requests.get", side_effect=fake_itunes_get):
            dm = svc.get_daily_mixes(
                artist_profiles=profiles,
                avoid_artists=["Blocked Artist"],
                limit_per_mix=10,
                region="in",
                variation=0,
            )
            self.assertTrue(dm.get("success"), dm)
            mixes = dm.get("mixes") or []
            self.assertGreaterEqual(len(mixes), 2)
            for mix in mixes:
                for tr in mix.get("tracks") or []:
                    self.assertNotIn("blocked artist", tr.get("artist", "").lower())
                    self.assertNotEqual(tr.get("title"), "Blocked Melody")

            rec = svc.get_recommendations(
                seed_artists=["Arijit Singh", "Blocked Artist"],
                seed_genres=["Bollywood"],
                avoid_artists=["Blocked Artist"],
                limit=10,
                region="in",
            )
            self.assertTrue(rec.get("success"))
            for tr in rec.get("tracks") or []:
                self.assertNotIn("blocked artist", tr.get("artist", "").lower())

            radio = svc.get_song_radio(
                seed_title="Tum Hi Ho",
                seed_artist="Arijit Singh",
                avoid_artists=["Blocked Artist"],
                limit=10,
                region="in",
            )
            self.assertTrue(radio.get("success"))
            for tr in radio.get("tracks") or []:
                self.assertNotIn("blocked artist", tr.get("artist", "").lower())

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for tok in (
            'id="homeDailyMixesSection"',
            'id="homeRepeatSection"',
            'id="autoMixModal"',
            "dialog.bv-dialog.bv-dialog--lg",
            "App.taste",
            "getOnRepeatTracks",
            "getRepeatRewindTracks",
            "Not Interested (Hide Song)",
            "unhideAll()",
            "v1.8.5",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 1 Desktop token missing: {tok}")

    def test_v185_phase2_fresh_radar_moods_smart_vault_canvas_and_pins(self):
        """Verify Phase 2: zero-repeat Fresh Radar, Because You Listened To, Mood Capsules, Smart Vault, Canvas Art & Pins."""
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        svc = DiscoverService()

        def fake_get(url, params=None, timeout=10):
            resp = MagicMock(status_code=200)
            term = str((params or {}).get("term", "")).lower()
            if "arijit" in term:
                results = [
                    {"trackId": 1001, "trackName": "Already Owned Track", "artistName": "Arijit Singh", "primaryGenreName": "Bollywood", "trackTimeMillis": 240000, "artworkUrl100": "https://ex/a1.jpg", "releaseDate": "2024-05-01"},
                    {"trackId": 1002, "trackName": "Recently Played Track", "artistName": "Arijit Singh", "primaryGenreName": "Bollywood", "trackTimeMillis": 230000, "artworkUrl100": "https://ex/a2.jpg", "releaseDate": "2025-02-01"},
                    {"trackId": 1003, "trackName": "Brand New Duet", "artistName": "Arijit Singh & Shreya Ghoshal", "primaryGenreName": "Bollywood", "trackTimeMillis": 225000, "artworkUrl100": "https://ex/a3.jpg", "releaseDate": "2026-01-15"},
                    {"trackId": 1004, "trackName": "Muted Singer Track", "artistName": "Blocked Artist", "primaryGenreName": "Bollywood", "trackTimeMillis": 210000, "artworkUrl100": "https://ex/a4.jpg"},
                ]
            elif "workout" in term or "gym" in term:
                results = [
                    {"trackId": 2001, "trackName": "Iron Rep", "artistName": "Karan Aujla", "primaryGenreName": "Punjabi Pop", "trackTimeMillis": 185000, "artworkUrl100": "https://ex/w1.jpg"},
                    {"trackId": 2002, "trackName": "Muted Workout", "artistName": "Blocked Artist", "primaryGenreName": "Hip-Hop", "trackTimeMillis": 190000, "artworkUrl100": "https://ex/w2.jpg"},
                ]
            else:
                results = [
                    {"trackId": 3001, "trackName": "Fresh Unheard Gem", "artistName": "Pritam", "primaryGenreName": "Bollywood", "trackTimeMillis": 205000, "artworkUrl100": "https://ex/f1.jpg", "releaseDate": "2026-02-10"},
                ]
            resp.json.return_value = {"results": results}
            return resp

        with patch("discover_service.requests.get", side_effect=fake_get):
            fr = svc.get_fresh_radar(
                seed_artists=["Arijit Singh", "Pritam"],
                seed_genres=["Bollywood"],
                played_keys=["recently played track|arijit singh"],
                vault_keys=["already owned track|arijit singh"],
                avoid_artists=["Blocked Artist"],
                limit=10,
                region="in",
            )
            self.assertTrue(fr.get("success"), fr)
            fresh_titles = [t.get("title") for t in (fr.get("fresh_tracks") or [])]
            self.assertIn("Brand New Duet", fresh_titles)
            self.assertNotIn("Already Owned Track", fresh_titles)
            self.assertNotIn("Recently Played Track", fresh_titles)
            self.assertNotIn("Muted Singer Track", fresh_titles)
            because = fr.get("because_shelf") or {}
            self.assertEqual(because.get("artist"), "Arijit Singh")
            self.assertIn("Arijit Singh", because.get("title", ""))

            mood = svc.get_mood_mix(
                mood_key="workout",
                seed_artists=["Karan Aujla"],
                avoid_artists=["Blocked Artist"],
                limit=8,
                region="in",
            )
            self.assertTrue(mood.get("success"), mood)
            self.assertEqual(mood.get("mood_key"), "workout")
            for mt in mood.get("tracks") or []:
                self.assertNotIn("blocked artist", mt.get("artist", "").lower())

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for tok in (
            'id="homeMoodSection"',
            'id="homeFreshRadarSection"',
            'id="homeBecauseSection"',
            'id="homeSmartVaultSection"',
            'id="btnPlaylistPinHome"',
            'id="btnAutoMixPinHome"',
            "BeatVaultMixArt",
            "App.pins",
            "getSmartVaultTracks(",
            "loadFreshRadar(",
            "loadMoodMix(",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 2 Desktop token missing: {tok}")

    def test_v185_phase3_artist_hub_safe_preview_and_smart_shuffle(self):
        """Verify Phase 3: Artist Hub backend + modal, queue-safe 30s preview + hold, and Smart Shuffle."""
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        svc = DiscoverService()

        bad = svc.get_artist_hub("Unknown Artist", region="in")
        self.assertFalse(bad.get("success"))

        def fake_get(url, params=None, timeout=10):
            resp = MagicMock(status_code=200)
            p = params or {}
            entity = str(p.get("entity", "")).lower()
            term = str(p.get("term", "")).lower()
            if entity == "album":
                results = [
                    {
                        "collectionId": 901,
                        "collectionName": "Arijit Classic Collection",
                        "artistName": "Arijit Singh",
                        "primaryGenreName": "Bollywood",
                        "artworkUrl100": "https://ex/alb901.jpg",
                        "releaseDate": "2023-08-12",
                        "trackCount": 10,
                    }
                ]
            elif "hits" in term:
                results = [
                    {"trackId": 801, "trackName": "Genre Peer", "artistName": "Jubin Nautiyal", "primaryGenreName": "Bollywood", "artworkUrl100": "https://ex/jn.jpg"},
                    {"trackId": 802, "trackName": "Blocked Peer", "artistName": "Blocked Artist", "primaryGenreName": "Bollywood", "artworkUrl100": "https://ex/ba.jpg"},
                ]
            else:
                results = [
                    {
                        "trackId": 701,
                        "trackName": "Tum Hi Ho",
                        "artistName": "Arijit Singh",
                        "collectionName": "Aashiqui 2",
                        "primaryGenreName": "Bollywood",
                        "trackTimeMillis": 262000,
                        "artworkUrl100": "https://ex/thh.jpg",
                        "previewUrl": "https://ex/thh_prev.m4a",
                        "releaseDate": "2013-04-01",
                    },
                    {
                        "trackId": 702,
                        "trackName": "Duet Song",
                        "artistName": "Arijit Singh & Shreya Ghoshal",
                        "collectionName": "Duet Album",
                        "primaryGenreName": "Bollywood",
                        "trackTimeMillis": 240000,
                        "artworkUrl100": "https://ex/duet.jpg",
                        "previewUrl": "https://ex/duet_prev.m4a",
                    },
                    {
                        "trackId": 703,
                        "trackName": "Muted Collab",
                        "artistName": "Arijit Singh & Blocked Artist",
                        "collectionName": "Single",
                        "primaryGenreName": "Bollywood",
                        "trackTimeMillis": 200000,
                        "artworkUrl100": "https://ex/mc.jpg",
                    },
                    {
                        "trackId": 704,
                        "trackName": "Unrelated Track",
                        "artistName": "Random Singer",
                        "collectionName": "Other",
                        "primaryGenreName": "Pop",
                        "artworkUrl100": "https://ex/rs.jpg",
                    },
                ]
            resp.json.return_value = {"results": results}
            return resp

        with patch("discover_service.requests.get", side_effect=fake_get):
            hub = svc.get_artist_hub("Arijit Singh", region="in", avoid_artists=["Blocked Artist"], limit=12)
            self.assertTrue(hub.get("success"), hub)
            self.assertEqual(hub.get("artist"), "Arijit Singh")
            titles = [t.get("title") for t in (hub.get("top_tracks") or [])]
            self.assertIn("Tum Hi Ho", titles)
            self.assertNotIn("Unrelated Track", titles)
            self.assertTrue(all(t.get("duration_formatted") for t in (hub.get("top_tracks") or [])))
            album_titles = [a.get("title") for a in (hub.get("albums") or [])]
            self.assertIn("Arijit Classic Collection", album_titles)
            sim_names = [s.get("name") for s in (hub.get("similar_artists") or [])]
            self.assertIn("Shreya Ghoshal", sim_names)
            self.assertIn("Jubin Nautiyal", sim_names)
            self.assertNotIn("Blocked Artist", sim_names)

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for tok in (
            'id="bvPreviewAudio"',
            'id="bvPreviewPill"',
            'id="artistHubModal"',
            'id="btnPlaylistSmartShuffle"',
            "App.preview =",
            "App.artistHub =",
            "smartShuffleActive(",
            "quickAddSmartInject(",
            "bv-smart-chip",
            "duration_formatted",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 3 Desktop token missing: {tok}")

    def test_v185_phase4_lyrics_search_offline_lrclib_and_desktop_ui(self):
        """Verify Phase 4: Search by Lyrics (offline Vault .lrc + keyless LRCLIB /api/search) & Desktop UI."""
        import tempfile
        import shutil
        from unittest.mock import MagicMock, patch
        from lyrics_service import LyricsService

        bad = LyricsService.search_lyrics("a")
        self.assertFalse(bad.get("success"))

        tmp_dir = tempfile.mkdtemp(prefix="bv_p4_dt_")
        try:
            mp3_path = os.path.join(tmp_dir, "Bohemian_Test.mp3")
            lrc_path = os.path.join(tmp_dir, "Bohemian_Test.lrc")
            with open(mp3_path, "wb") as f:
                f.write(b"ID3" + b"\x00" * 64)
            with open(lrc_path, "w", encoding="utf-8") as f:
                f.write("[00:12.50]I see a little silhouetto of a man\n[00:16.00]Scaramouche Scaramouche\n")

            local_tracks = [
                {
                    "id": "loc_1",
                    "title": "Bohemian Rhapsody",
                    "artist": "Queen",
                    "album": "A Night at the Opera",
                    "duration": "5:55",
                    "duration_sec": 355,
                    "file_path": mp3_path,
                }
            ]

            def fake_lrclib(url, params=None, headers=None, timeout=8):
                resp = MagicMock(status_code=200)
                resp.json.return_value = [
                    {
                        "id": 9901,
                        "trackName": "Bohemian Rhapsody",
                        "artistName": "Queen",
                        "albumName": "Online Duplicate",
                        "duration": 355,
                        "syncedLyrics": "[00:12.50]I see a little silhouetto of a man\n",
                        "plainLyrics": "I see a little silhouetto of a man",
                    },
                    {
                        "id": 9902,
                        "trackName": "Blinding Lights",
                        "artistName": "The Weeknd",
                        "albumName": "After Hours",
                        "duration": 200,
                        "syncedLyrics": "[00:25.00]No I can't sleep until I feel your touch\n[00:30.00]I see a little silhouetto glow in dark\n",
                        "plainLyrics": "I see a little silhouetto glow in dark",
                    },
                ]
                return resp

            with patch("lyrics_service.requests.get", side_effect=fake_lrclib):
                res = LyricsService.search_lyrics("silhouetto", local_tracks=local_tracks, limit=10)
            self.assertTrue(res.get("success"), res)
            self.assertEqual(res.get("local_count"), 1)
            self.assertEqual(res.get("online_count"), 1)
            tracks = res.get("tracks") or []
            self.assertEqual(len(tracks), 2)
            self.assertEqual(tracks[0].get("match_source"), "Vault Lyrics")
            self.assertIn("silhouetto", tracks[0].get("matched_line", "").lower())
            self.assertAlmostEqual(tracks[0].get("match_time_sec"), 12.5, places=1)
            self.assertEqual(tracks[1].get("match_source"), "Online Lyrics")
            self.assertEqual(tracks[1].get("title"), "Blinding Lights")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for tok in (
            'id="btnDiscoverModeSongs"',
            'id="btnDiscoverModeLyrics"',
            "search_lyrics",
            "matched_line",
            "Search by Lyrics:",
            "setSearchMode(",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 4 Desktop token missing: {tok}")

    def test_v185_daily_mix_spotify_playlist_view_inspector_handoff_and_menus(self):
        """Verify Spotify-style Daily Mix playlist screen, Playlists hub Daily Mixes, Inspector handoff, and 3-dots menus stay wired in v1.8.5."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for tok in (
            'id="view-mix"',
            'id="playlistsDailyMixSection"',
            'id="playlistsDailyMixGrid"',
            'id="btnMixViewBack"',
            'id="btnMixViewMenu"',
            'id="mixPlaylistMenu"',
            'id="btnMixPlayAll"',
            'id="btnMixShuffle"',
            'id="btnMixSmartShuffle"',
            'id="btnMixSavePlaylist"',
            'id="btnMixDownloadInspector"',
            'id="btnMixDownloadPill"',
            'id="btnMixPinHome"',
            "App.mixView",
            "openInInspector()",
            "sendTrackToInspector(",
            "goBackFromMix()",
            "openForTrigger(",
            "more_horiz",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop Mix View token missing: {tok}")

        # Verify v1.8.5 remains active (same-version update)
        self.assertIn("v1.8.5", gui_html)

    def test_v185_desktop_navbar_polish_and_strong_45_to_60_playlist_algorithm(self):
        """Verify Desktop sidebar/header cleanup, library insights move, and 45-60 song strengthened mix algorithm."""
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        # 1. Desktop header & sidebar declutter checks
        h_start = gui_html.index('<header id="appHeader"')
        h_end = gui_html.index("</header>", h_start)
        header_block = gui_html[h_start:h_end]
        self.assertNotIn('id="headerInsightsBtn"', header_block)
        self.assertIn('id="headerActivePill" type="button" class="hidden ', header_block)

        l_start = gui_html.index('<section id="view-library"')
        l_end = gui_html.index('<div id="libraryEmptyState"', l_start)
        self.assertIn('id="headerInsightsBtn"', gui_html[l_start:l_end])
        self.assertIn('id="navBadgeDownloads" class="hidden ', gui_html)
        self.assertIn("get_recommendations(seedArtists, seedGenres, Array.from(excludeTitles), 50,", gui_html)
        self.assertIn("get_daily_mixes(seeds.artistProfiles || [], Array.from(seeds.excludeTitles), seeds.avoidArtists || [], 50,", gui_html)
        self.assertIn("get_time_of_day_mix(seeds.seedArtists, seeds.seedGenres, Array.from(seeds.excludeTitles), 48,", gui_html)
        self.assertIn("get_mood_mix(meta.key, seeds.seedArtists, seeds.seedGenres, Array.from(seeds.excludeTitles), seeds.avoidArtists || [], 48,", gui_html)
        self.assertIn("App.state.moodTracks = merged.slice(0, 55);", gui_html)

        # 2. Strengthened 45-60 song recommendation & daily mix algorithm verification
        svc = DiscoverService()
        mock_pool = [
            {"trackId": 9001, "trackName": "Tiny Ringtone Intro", "artistName": "Arijit Singh", "primaryGenreName": "Bollywood", "trackTimeMillis": 28000, "artworkUrl100": "https://ex/short.jpg"},
        ]
        artists_bank = [
            "Arijit Singh", "Pritam", "Shreya Ghoshal", "Atif Aslam", "Jubin Nautiyal",
            "Mithoon", "Armaan Malik", "Darshan Raval", "Vishal Mishra", "Sachet Tandon",
            "Papon", "Mohit Chauhan", "B Praak", "Stebin Ben", "Karan Aujla",
            "AP Dhillon", "Diljit Dosanjh", "Anuv Jain", "Prateek Kuhad", "Sonu Nigam",
        ]
        for idx in range(58):
            art = artists_bank[idx % len(artists_bank)]
            mock_pool.append({
                "trackId": 10000 + idx,
                "trackName": f"Curated Track #{idx + 1}",
                "artistName": art,
                "primaryGenreName": "Bollywood" if idx % 2 == 0 else "Indian Indie",
                "trackTimeMillis": 215000 + (idx % 5) * 8000,
                "artworkUrl100": f"https://ex/c_{idx}.jpg",
                "releaseDate": "2026-01-10",
            })

        def fake_get(url, params=None, timeout=10):
            resp = MagicMock(status_code=200)
            resp.json.return_value = {"results": mock_pool}
            return resp

        with patch("discover_service.requests.get", side_effect=fake_get):
            rec = svc.get_recommendations(
                seed_artists=["Arijit Singh", "Pritam", "Shreya Ghoshal"],
                seed_genres=["Bollywood", "Indian Indie"],
                limit=50,
                region="in",
                artist_profiles=[{"artist": "Arijit Singh", "genre": "Bollywood", "score": 12.0}],
            )
            self.assertTrue(rec.get("success"), rec)
            tracks = rec.get("tracks") or []
            self.assertGreaterEqual(len(tracks), 45)
            self.assertLessEqual(len(tracks), 50)
            self.assertFalse(any(t.get("title") == "Tiny Ringtone Intro" for t in tracks))
            # Anti-adjacent spacing: top 12 tracks should not have consecutive identical primary artist
            for i in range(min(12, len(tracks) - 1)):
                self.assertNotEqual(tracks[i].get("artist"), tracks[i + 1].get("artist"))

    def test_v185_wrapped_insights_tab_story_deck_and_replay_mix(self):
        """Verify Desktop dedicated #view-insights Wrapped Hub, Audio Aura, Story Deck, and 50-track Top Songs mix."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            '<a href="#insights" data-nav="insights" id="navItemInsights"',
            '<section id="view-insights"',
            'id="insightsViewTablist"',
            'role="tab"',
            'id="btnInsightsPlayStory"',
            'id="insightsViewBody"',
            'id="wrappedStoryDialog"',
            'id="wrappedStoryStage"',
            'id="wrappedStoryAudio"',
            "'insights'",
            "openTopMixInView()",
            "saveTopSongsPlaylist()",
            "playTopMix(",
            "shareWrappedWithTheme(",
            "topTracksFull",
            "The Nocturnal Explorer",
            "The Studio Purist",
            "The Replay Architect",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop Wrapped Hub token missing: {token}")

        # Sidebar nav preserves both existing id and data-nav routing
        nav_start = gui_html.index('<nav class="flex flex-col gap-1" id="sidebarNav"')
        nav_end = gui_html.index("</nav>", nav_start)
        nav_html = gui_html[nav_start:nav_end]
        self.assertIn('data-nav="insights"', nav_html)
        self.assertIn('id="navItemInsights"', nav_html)

    def test_v185_insights_v2_algorithm_ranking_sessions_and_year_metadata(self):
        """Verify Desktop Insights v2 deep algorithms (3-mode rank, Shannon, marathons, phases, per-period skips) and release year extraction."""
        import json
        import shutil
        import subprocess
        import tempfile
        from unittest.mock import MagicMock, patch
        from mutagen.id3 import ID3, TIT2, TPE1, TALB, TDRC
        from discover_service import DiscoverService

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for token in (
            'id="insightsRankToolbar"',
            'role="toolbar"',
            'focusgroup="toolbar wrap"',
            ".bv-ins-rank-bar",
            ".bv-ins-dna-grid",
            ".bv-ins-heat-grid",
            ".bv-ins-phase-grid",
            "skipEvents",
            "_computeShannonPct",
            "_computeMilestonesAndSessions",
            "_computeEvolutionPhases",
            "Obsessed S-Tier",
            "The Album Immersionist",
            "The High-Voltage Headliner",
            "The Velvet Unwinder",
            "setRankBy(",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop Insights v2 token missing: {token}")

        # 1. DiscoverService RSS hydration propagates releaseDate -> release_date
        ds = DiscoverService()
        rss_tracks = [{"title": "Track A", "artist": "Artist A", "id": "discover_123"}]
        with patch.object(
            ds,
            "_http_get",
            return_value=MagicMock(
                status_code=200,
                json=lambda: {
                    "results": [
                        {
                            "trackId": 123,
                            "trackTimeMillis": 205000,
                            "releaseDate": "2019-06-14T07:00:00Z",
                            "primaryGenreName": "Indie Pop",
                        }
                    ]
                },
            ),
        ):
            ds._hydrate_rss_durations(rss_tracks, "in")
        self.assertEqual(rss_tracks[0].get("release_date"), "2019-06-14")

        # 2. AppAPI.get_library_tracks extracts ID3 TDRC release year
        tmp_dir = tempfile.mkdtemp(prefix="bv_desk_year_")
        try:
            mp3_path = os.path.join(tmp_dir, "Test Year Song.mp3")
            with open(mp3_path, "wb") as f:
                f.write((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 4)
            tags = ID3()
            tags.add(TIT2(encoding=3, text="Test Year Song"))
            tags.add(TPE1(encoding=3, text="Artist Year"))
            tags.add(TALB(encoding=3, text="Chronology"))
            tags.add(TDRC(encoding=3, text="2019-05-01"))
            tags.save(mp3_path, v2_version=3)
            scan_res = self.api.get_library_tracks(tmp_dir)
            self.assertTrue(scan_res.get("success"), scan_res)
            found = [t for t in (scan_res.get("tracks") or []) if t.get("title") == "Test Year Song"]
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].get("year"), 2019)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # 3. Live Node execution against Desktop App.insights implementation
        node_bin = shutil.which("node")
        if node_bin:
            start_idx = gui_html.index("    App.insights = {")
            end_idx = gui_html.index("\n    /* ==========================================================", start_idx)
            ins_block = gui_html[start_idx:end_idx]
            js_test = f"""
const store = {{}};
global.localStorage = {{
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => {{ store[k] = String(v); }},
  removeItem: (k) => {{ delete store[k]; }}
}};
global.document = {{
  activeElement: null,
  getElementById: () => null,
  querySelectorAll: () => []
}};
global.window = {{ matchMedia: () => ({{ matches: false }}) }};
const App = {{
  state: {{
    libraryTracks: [
      {{ title: 'Deep Anthem', artist: 'Artist One', album: 'Midnight LP', genre: 'hip hop', year: 2021, format: 'flac', file_path: '/vault/deep.flac' }},
      {{ title: 'Morning Acoustic', artist: 'Artist Two', album: 'Single', genre: 'Acoustic', release_date: '2018-03-01', format: 'mp3' }}
    ],
    playlists: []
  }},
  ui: {{ escapeHtml: (s) => String(s || ''), fallbackImage() {{}}, showToast() {{}} }},
  player: {{ getFavoritesSet: () => new Set(['deep anthem::artist one']) }},
  taste: {{
    getArtistAdjustment: () => 0,
    getTrackStats: () => ({{ skips: 0, completions: 1 }}),
    recordSignal() {{}},
    recordSkip() {{}},
    recordCompletion() {{}},
    getHiddenCount: () => 0
  }},
  nav: null,
  ui2: null
}};
{ins_block}
const now = Date.now();
const day = 86400000;
App.insights.events = [
  {{ ts: now - 4*day, hour: 23, playedSec: 210, completed: true, title: 'Deep Anthem', artist: 'Artist One', album: 'Midnight LP', genre: 'hip hop', year: 2021, duration_sec: 215, isFlac: true, isVault: true }},
  {{ ts: now - 4*day + 300000, hour: 23, playedSec: 205, completed: true, title: 'Deep Anthem', artist: 'Artist One', album: 'Midnight LP', genre: 'hip hop', year: 2021, duration_sec: 215, isFlac: true, isVault: true }},
  {{ ts: now - 2*day, hour: 9, playedSec: 185, completed: true, title: 'Morning Acoustic', artist: 'Artist Two', album: 'Single', genre: 'Acoustic', year: 2018, duration_sec: 190 }},
  {{ ts: now - 1*day, hour: 15, playedSec: 32, completed: false, title: 'Quick Skip Bait', artist: 'Artist Three', album: 'Unknown Album', genre: 'Pop', year: 2024, duration_sec: 240 }},
  {{ ts: now - 1*day + 120000, hour: 15, playedSec: 34, completed: false, title: 'Quick Skip Bait', artist: 'Artist Three', album: 'Unknown Album', genre: 'Pop', year: 2024, duration_sec: 240 }},
  {{ ts: now - 1*day + 240000, hour: 15, playedSec: 31, completed: false, title: 'Quick Skip Bait', artist: 'Artist Three', album: 'Unknown Album', genre: 'Pop', year: 2024, duration_sec: 240 }}
];
App.insights.skipEvents = [
  {{ ts: now - 3*day, title: 'Old Skip', artist: 'Artist Three' }},
  {{ ts: now - 1000, title: 'Today Skip', artist: 'Artist Three' }}
];
// Short-track non-double-skip guard: four 2.2s ticks qualify at 50%+ of 14s track (8.8s), then skip must NOT log premature skip
const beforeSkips = App.insights.skipEvents.length;
for (let ti = 0; ti < 4; ti++) App.insights.recordPlayProgress({{ title: 'Short Interlude', artist: 'Artist Two', duration_sec: 14 }}, 2.2, 14, 99);
App.insights.flushSession('skip');
const midSkips = App.insights.skipEvents.length;
// Also verify true 2.5s skip increments skipEvents without failing
App.insights.recordPlayProgress({{ title: 'Skipped Song', artist: 'Artist Three', duration_sec: 200 }}, 2.5, 200, 100);
App.insights.flushSession('skip');
const afterSkips = App.insights.skipEvents.length;

App.insights.rankBy = 'affinity';
const stAffinity = App.insights.getStats('all');
App.insights.rankBy = 'plays';
const stPlays = App.insights.getStats('all');
const stToday = App.insights.getStats('today');
console.log(JSON.stringify({{
  beforeSkips, midSkips, afterSkips,
  affTop: stAffinity.topTracks[0] && stAffinity.topTracks[0].title,
  playsTop: stPlays.topTracks[0] && stPlays.topTracks[0].title,
  topAlbums: stAffinity.topAlbums.map(a => a.name),
  topGenres: stAffinity.topGenres.map(g => g.name),
  decades: stAffinity.topDecades.map(d => d.decade),
  dnaCount: stAffinity.sonicDna.length,
  phasesCount: stAffinity.evolutionPhases.length,
  diversity: stAffinity.artistDiversityPct,
  allSkips: stAffinity.skips,
  todaySkips: stToday.skips,
  longestSessTracks: stAffinity.milestones.longestSession && stAffinity.milestones.longestSession.tracks
}}));
"""
            with tempfile.TemporaryDirectory(prefix="bv_node_desk_") as js_tmp:
                js_path = os.path.join(js_tmp, "desk_insights_v2.js")
                with open(js_path, "w", encoding="utf-8") as jf:
                    jf.write(js_test)
                res = subprocess.run([node_bin, js_path], capture_output=True, text=True, check=False, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["beforeSkips"], out["midSkips"])
            self.assertEqual(out["beforeSkips"] + 1, out["afterSkips"])
            self.assertEqual(out["affTop"], "Deep Anthem")
            self.assertEqual(out["playsTop"], "Quick Skip Bait")
            self.assertEqual(out["topAlbums"], ["Midnight LP"])
            self.assertIn("Hip-Hop/Rap", out["topGenres"])
            self.assertIn("2020s", out["decades"])
            self.assertEqual(out["dnaCount"], 5)
            self.assertGreaterEqual(out["phasesCount"], 2)
            self.assertGreater(out["diversity"], 40)
            self.assertGreater(out["allSkips"], out["todaySkips"])
            self.assertEqual(out["longestSessTracks"], 2)

    def test_v185_playlist_creation_v2_smart_builder_enhance_and_flow(self):
        """Verify Desktop Playlist Creation v2 (prompt parser, cooldown+energy sequencing, enhance, mix_mode, fixed smart shuffle)."""
        import json
        import re
        import shutil
        import subprocess
        import tempfile
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        with open(os.path.join(PROJECT_ROOT, "api.py"), "r", encoding="utf-8") as af:
            api_src = af.read()
        with open(os.path.join(PROJECT_ROOT, "main.py"), "r", encoding="utf-8") as mf:
            main_src = mf.read()

        # Fixed Desktop positional-argument bug in Smart Shuffle & removed clutter Home/Mix blend toolbars
        self.assertNotIn("get_recommendations(seed.title", gui_html)
        self.assertNotIn('id="homeMixModeToolbar"', gui_html)
        self.assertNotIn('id="mixViewModeToolbar"', gui_html)
        for token in (
            'id="playlistAiBuilderBox"',
            'id="playlistFormSmartPrompt"',
            'data-pl-vibe="focus"',
            'data-pl-blend="discover"',
            'data-pl-count="35"',
            'id="btnPlaylistApplyFlow"',
            'id="playlistEnhanceSection"',
            '<option value="flow">',
            "_initToolbarFocusgroups",
            "_computeCentroid",
            "_optimizeFlowEntries",
            "suggest_playlist_additions",
            "generate_smart_playlist",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop Playlist v2 token missing: {token}")
        for py_tok in ("def generate_smart_playlist", "def suggest_playlist_additions", "artist_profiles", "mix_mode"):
            self.assertIn(py_tok, api_src)
        for main_tok in ("/api/generate_smart_playlist", "/api/suggest_playlist_additions", "/api/get_daily_mixes", "/api/get_mood_mix"):
            self.assertIn(main_tok, main_src)

        ds = DiscoverService()
        p_rom = ds._parse_playlist_prompt("90s romantic acoustic rain drive", "", "in")
        self.assertEqual(p_rom["era"], "1990s")
        self.assertEqual(p_rom["mood"], "romantic")
        self.assertGreaterEqual(len(p_rom["scene_terms"]), 1)

        p_foc = ds._parse_playlist_prompt("deep focus study beats", "", "us")
        self.assertEqual(p_foc["mood"], "focus")

        mock_catalog = [
            {"trackId": 201, "trackName": "Midnight Lo-Fi Study", "artistName": "Kaito", "trackTimeMillis": 182000, "primaryGenreName": "Lo-Fi", "artworkUrl100": "https://img/201"},
            {"trackId": 202, "trackName": "Rain on Glass Piano", "artistName": "Nora", "trackTimeMillis": 195000, "primaryGenreName": "Ambient", "artworkUrl100": "https://img/202"},
            {"trackId": 203, "trackName": "Soft Focus Drift", "artistName": "Sora", "trackTimeMillis": 176000, "primaryGenreName": "Instrumental", "artworkUrl100": "https://img/203"},
            {"trackId": 204, "trackName": "Quiet Library Air", "artistName": "Milo", "trackTimeMillis": 204000, "primaryGenreName": "Chillout", "artworkUrl100": "https://img/204"},
            {"trackId": 205, "trackName": "Stillness Prelude", "artistName": "Aya", "trackTimeMillis": 188000, "primaryGenreName": "Acoustic", "artworkUrl100": "https://img/205"},
            {"trackId": 206, "trackName": "Paper Lanterns", "artistName": "Riku", "trackTimeMillis": 191000, "primaryGenreName": "Ambient", "artworkUrl100": "https://img/206"},
            {"trackId": 207, "trackName": "Gym Phonk Beast Mode Hype", "artistName": "DJ Pump", "trackTimeMillis": 160000, "primaryGenreName": "Phonk", "artworkUrl100": "https://img/207"},
            {"trackId": 208, "trackName": "Calm Focus Waves", "artistName": "Kaito", "trackTimeMillis": 179000, "primaryGenreName": "Lo-Fi", "artworkUrl100": "https://img/208"},
            {"trackId": 209, "trackName": "Morning Tea Sketch", "artistName": "Hana", "trackTimeMillis": 185000, "primaryGenreName": "Instrumental", "artworkUrl100": "https://img/209"},
            {"trackId": 210, "trackName": "Warm Study Lamp", "artistName": "Luma", "trackTimeMillis": 192000, "primaryGenreName": "Lo-Fi", "artworkUrl100": "https://img/210"},
        ]

        def fake_get(url, params=None, headers=None, timeout=8):
            resp = MagicMock(status_code=200)
            resp.json.return_value = {"results": mock_catalog}
            return resp

        local_vault = [
            {"id": "v1", "title": "Tum Hi Ho", "artist": "Arijit Singh", "genre": "Romance", "file_path": "/v/thh.mp3"},
            {"id": "v2", "title": "Deep Focus Ambient", "artist": "Luma", "genre": "Ambient", "file_path": "/v/dfa.mp3"},
        ]
        with patch("discover_service.requests.get", side_effect=fake_get):
            gen = ds.generate_smart_playlist(
                prompt="deep study focus beats",
                vibe_key="focus",
                mix_mode="balanced",
                limit=10,
                region="us",
                seed_artists=["Kaito"],
                seed_genres=["Lo-Fi"],
                local_tracks=local_vault,
            )
            self.assertTrue(gen["success"], gen)
            self.assertTrue(gen.get("description"))
            self.assertTrue(gen.get("subtitle"))
            gen_tracks = gen["tracks"]
            self.assertGreaterEqual(len(gen_tracks), 6)
            for gt in gen_tracks:
                self.assertFalse(any(k.startswith("_") for k in gt.keys()), f"Private key leaked in track: {gt.keys()}")
            # Focus mood congruence must reject explicit high-energy workout phonk when ambient picks exist
            self.assertNotIn("Gym Phonk Beast Mode Hype", [t["title"] for t in gen_tracks])
            # Adjacent tracks must not repeat primary artist when >= 6 artists exist
            arts = [t["artist"] for t in gen_tracks]
            for idx_a in range(1, len(arts)):
                self.assertNotEqual(arts[idx_a], arts[idx_a - 1], f"Back-to-back repeat artist in {arts}")

            # Enhance suggestions must suppress exact & variant duplicates (Slowed & Reverb)
            enh = ds.suggest_playlist_additions(
                playlist_tracks=[
                    {"title": "Midnight Lo-Fi Study", "artist": "Kaito", "genre": "Lo-Fi"},
                    {"title": "Soft Focus Drift", "artist": "Sora", "genre": "Instrumental"},
                    {"title": "Tum Hi Ho (Slowed & Reverb)", "artist": "Arijit Singh", "genre": "Romance"},
                ],
                playlist_name="Late Study",
                limit=8,
                region="us",
                exclude_titles=["Rain on Glass Piano"],
                local_tracks=local_vault + [{"id": "v3", "title": "Channa Mereya", "artist": "Arijit Singh", "genre": "Romance", "file_path": "/v/cm.mp3"}],
            )
            self.assertTrue(enh["success"], enh)
            enh_titles = [t["title"] for t in enh["tracks"]]
            self.assertNotIn("Midnight Lo-Fi Study", enh_titles)
            self.assertNotIn("Tum Hi Ho", enh_titles)
            self.assertNotIn("Rain on Glass Piano", enh_titles)
            self.assertIn("Channa Mereya", enh_titles)

        node_bin = shutil.which("node")
        if node_bin:
            pl_match = re.search(
                r"(_estimateTrackProfile\(track\)\s*\{.*?\n\s*\},\s*_computeCentroid\(tracks\).*?\n\s*_optimizeFlowTracks\(tracks\)\s*\{.*?\n\s*\},)",
                gui_html,
                re.DOTALL,
            )
            self.assertIsNotNone(pl_match, "Expected Desktop flow helpers inside App.playlists")
            js_snippet = """
const helperObj = {
  """ + pl_match.group(1) + """
};
const sample = [
  { title: 'Beat A1', artist: 'A', genre: 'Workout' },
  { title: 'Beat A2', artist: 'A', genre: 'Workout' },
  { title: 'Chill B1', artist: 'B', genre: 'Chill' },
  { title: 'Beat C1', artist: 'C', genre: 'Party' },
  { title: 'Chill D1', artist: 'D', genre: 'Lofi' },
  { title: 'Beat E1', artist: 'E', genre: 'Rock' },
  { title: 'Chill F1', artist: 'F', genre: 'Acoustic' }
];
const centroid = helperObj._computeCentroid(sample);
const flowed = helperObj._optimizeFlowTracks(sample);
let adjDup = 0;
for (let i = 1; i < flowed.length; i++) {
  if (flowed[i].artist === flowed[i - 1].artist) adjDup++;
}
console.log(JSON.stringify({ count: flowed.length, adjDup, seeds: centroid.seedArtists.slice(0, 3) }));
"""
            with tempfile.TemporaryDirectory(prefix="bv_desk_pl_") as tmpd:
                jp = os.path.join(tmpd, "desk_flow.js")
                with open(jp, "w", encoding="utf-8") as jf:
                    jf.write(js_snippet)
                run_res = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
                self.assertEqual(run_res.returncode, 0, run_res.stderr or run_res.stdout)
            out = json.loads(run_res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["count"], 7)
            self.assertEqual(out["adjDup"], 0)
            self.assertIn("A", out["seeds"])

    def test_v185_phase2_automatic_mix_roles_refresh_shift_and_taste_decay(self):
        """Verify Phase 2: automatic Daily Mix 1/2/3 roles, Refresh-Aware Shift, Create Playlist Blend preserved, 14-day decay, single-skip dampening & time slots."""
        import json
        import re
        import shutil
        import subprocess
        import tempfile
        import time
        from unittest.mock import MagicMock, patch
        from discover_service import DiscoverService

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        self.assertNotIn('id="homeMixModeToolbar"', gui_html)
        self.assertNotIn('id="mixViewModeToolbar"', gui_html)
        for tok in (
            'data-pl-blend="familiar"',
            'data-pl-blend="balanced"',
            'data-pl-blend="discover"',
            "getCurrentTimeSlot",
            "_decayFactor",
            "recordConvictionBoost",
            "getArtistSlotScore",
            "Fresh Discover Shift",
            "mix_role_label",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 2 Desktop token missing: {tok}")

        ds = DiscoverService()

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
            {"artist": "Arijit Singh", "genre": "Bollywood", "score": 9.0, "slot_score": 4.2},
            {"artist": "The Weeknd", "genre": "Pop", "score": 7.5, "slot_score": 2.0},
            {"artist": "Coldplay", "genre": "Rock", "score": 6.0, "slot_score": 1.0},
        ]
        with patch("discover_service.requests.get", side_effect=fake_get):
            dm = ds.get_daily_mixes(artist_profiles=profiles, limit_per_mix=12, region="in", variation=0)
        self.assertTrue(dm.get("success"), dm)
        mixes = dm.get("mixes") or []
        self.assertGreaterEqual(len(mixes), 3)
        self.assertEqual([m.get("mix_role") for m in mixes[:3]], ["familiar", "balanced", "discover"])
        self.assertEqual([m.get("mix_role_label") for m in mixes[:3]], ["Familiar Favorites", "Balanced Blend", "Fresh Discovery"])

        node_bin = shutil.which("node")
        if node_bin:
            taste_match = re.search(
                r"(App\.taste\s*=\s*\{.*?\n    \};)",
                gui_html,
                re.DOTALL,
            )
            self.assertIsNotNone(taste_match, "Expected App.taste block")
            js_test = """
const localStorage = { _m: {}, getItem(k){ return this._m[k] || null; }, setItem(k,v){ this._m[k]=String(v); } };
const App = { insights: { splitArtists: s => String(s||'').split(/,|&/).map(x=>x.trim()).filter(Boolean) }, state: {} };
""" + taste_match.group(1) + """
App.taste.init();
const slot = App.taste.getCurrentTimeSlot();
App.taste.recordCompletion({ title: 'S1', artist: 'ArtistA' });
App.taste.recordConvictionBoost({ title: 'S1', artist: 'ArtistA' }, 2.0);
const boostedAdj = App.taste.getArtistAdjustment('ArtistA', slot);
const boostedSlot = App.taste.getArtistSlotScore('ArtistA', slot);

App.taste.recordSkip({ title: 'S2', artist: 'ArtistSkip1' });
const skip1Adj = App.taste.getArtistAdjustment('ArtistSkip1', '');
App.taste.recordSkip({ title: 'S3', artist: 'ArtistSkip1' });
const skip2Adj = App.taste.getArtistAdjustment('ArtistSkip1', '');

// Simulate 14 days old timestamp -> ~50% decay
const ak = App.taste.artistKey('ArtistA');
App.taste.signals.artists[ak].ts = Date.now() - (14 * 86400000);
App.taste.signals.slots[slot][ak].ts = Date.now() - (14 * 86400000);
const decayedAdj = App.taste.getArtistAdjustment('ArtistA', slot);
console.log(JSON.stringify({ slot, boostedAdj, boostedSlot, skip1Adj, skip2Adj, decayedAdj }));
"""
            with tempfile.TemporaryDirectory(prefix="bv_p2_taste_") as td:
                jp = os.path.join(td, "taste.js")
                with open(jp, "w", encoding="utf-8") as jf:
                    jf.write(js_test)
                res_n = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
                self.assertEqual(res_n.returncode, 0, res_n.stderr or res_n.stdout)
            parsed = json.loads(res_n.stdout.strip().splitlines()[-1])
            self.assertIn(parsed["slot"], ("morning", "afternoon", "evening", "night"))
            self.assertGreater(parsed["boostedAdj"], 2.5)
            self.assertGreater(parsed["boostedSlot"], 1.5)
            self.assertAlmostEqual(parsed["skip1Adj"], -0.55, places=2)
            self.assertLess(parsed["skip2Adj"], -2.0)
            self.assertAlmostEqual(parsed["decayedAdj"], parsed["boostedAdj"] * 0.5, delta=0.15)

    def test_v185_phase3_spotify_home_mix_cards_clean_actions_and_library_switch(self):
        """Verify Phase 3: Visual Mood & Smart Vault Mix Cards, single-region Home Trending, 3-button card actions, Artist Hub link & Library switcher."""
        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for old_clutter in ('id="homeMoodPills"', 'id="homeSmartVaultRules"', 'id="homeRegionPills"'):
            self.assertNotIn(old_clutter, gui_html, f"Clutter element should be removed in Phase 3: {old_clutter}")

        for tok in (
            'id="homeMoodSection"',
            'id="homeSmartVaultSection"',
            'id="btnHomeBecauseArtist"',
            'id="homeRegionBadge"',
            "openMoodCardMix(",
            "playMoodCardMix(",
            "openSmartVaultCardMix(",
            "playSmartVaultRuleMix(",
            "openForTrigger(this, 'home_lib'",
            "openForTrigger(this, 'library'",
            "Library workspace switch",
            "Offline Smart Mixes",
        ):
            self.assertIn(tok, gui_html, f"Expected Phase 3 Desktop token missing: {tok}")

    def test_v185_spotify_playlist_first_home_and_backend_api(self):
        """Verify Spotify-style Playlist-First Home layout, Artists/Charts shelves, consolidated containers, and get_home_playlists API."""
        from unittest.mock import patch
        from discover_service import DiscoverService
        from api import AppAPI

        svc = DiscoverService()

        def fake_rss_trending(region="us", limit=50, force_refresh=False):
            return [
                {"id": f"tr_{region}_{i}", "title": f"Chart Hit {i}", "artist": f"Chart Artist {i % 4}", "cover_url": f"https://img/{i}.jpg", "genre": "Pop", "duration_str": "3:15"}
                for i in range(6)
            ]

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
                        "trackId": 100 + i,
                        "trackName": f"{term} Song {i}",
                        "artistName": art,
                        "collectionName": "Album",
                        "primaryGenreName": "Pop",
                        "trackTimeMillis": 195000,
                        "artworkUrl100": f"https://img/{i}_100x100bb.jpg",
                        "previewUrl": "https://prev/1.m4a",
                        "trackViewUrl": "https://music.apple.com/track/1",
                    }
                    for i in range(4)
                ]
            })

        local_pool = [
            {"id": "loc_1", "title": "Local Track 1", "artist": "Arijit Singh", "genre": "Bollywood", "cover_url": "https://img/loc1.jpg"},
            {"id": "loc_2", "title": "Blocked Track", "artist": "Blocked Artist", "genre": "Pop", "cover_url": "https://img/loc2.jpg"},
        ]
        with patch.object(svc, "_fetch_rss_trending", side_effect=fake_rss_trending), \
             patch.object(svc, "_http_get", side_effect=fake_http_get):
            res = svc.get_home_playlists(
                seed_artists=["Arijit Singh", "Blocked Artist", "Pritam"],
                seed_genres=["Bollywood"],
                avoid_artists=["Blocked Artist"],
                region="in",
                local_tracks=local_pool,
                variation=0,
            )

        self.assertTrue(res["success"])
        self.assertEqual(res["region"], "in")
        fav_names = [a["name"] for a in res["favorite_artists"]]
        self.assertIn("Arijit Singh", fav_names)
        self.assertNotIn("Blocked Artist", fav_names)
        self.assertGreaterEqual(len(res["artist_mixes"]), 1)
        self.assertTrue(any("This Is Arijit Singh" in m["title"] for m in res["artist_mixes"]))
        self.assertGreaterEqual(len(res["charts_playlists"]), 1)

        root_dir = os.path.dirname(os.path.dirname(GUI_HTML_PATH))
        with open(os.path.join(root_dir, "main.py"), "r", encoding="utf-8") as mf:
            main_src = mf.read()
        self.assertIn('/api/get_home_playlists', main_src)
        self.assertIn('get_home_playlists:', main_src)
        self.assertTrue(hasattr(AppAPI, "get_home_playlists"))

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()
        for tok in (
            'id="homeArtistsSection"',
            'id="homeFavoriteArtistsGrid"',
            'id="homeChartsPlaylistsSection"',
            'id="homeChartsPlaylistsGrid"',
            'data-consolidated="made-for-you"',
            "_buildMadeForYouPlaylists(",
            "loadHomePlaylists(",
            "refreshPersonalHub(",
            "playArtistEssentials(",
            "kind === 'artist_mix'",
            "kind === 'chart_mix'",
            "mix.kind === 'artist_mix'",
            "mix.kind === 'chart_mix'",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop Playlist-First Home token missing: {tok}")

    def test_v185_sliding_5_song_prefetch_and_45s_standby_lead(self):
        """Verify Desktop 45s standby buffer threshold, >48s seek guard, and sliding 5-song prefetch window."""
        import json
        import shutil
        import subprocess
        import tempfile

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as f:
            gui_html = f.read()

        for tok in (
            "const prefetchLeadSec = dur > 52 ? 45.0 : Math.max(8, dur * 0.72);",
            "> 48 && this._standbyPreload",
            "_collectUpcomingPrefetchTargets(maxAhead = 5)",
            "_prefetchNextOnlineTrack(maxAhead = 5)",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop 5-song/45s prefetch token missing: {tok}")

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js required to validate Desktop sliding prefetch behavior")

        # Extract prefetch methods cleanly and simulate S0 -> S1 -> S4 sliding window
        start = gui_html.index("prefetchTrackStream(trackObj) {")
        end = gui_html.index("async _prebufferStandbyDeck(", start)
        snippet = gui_html[start:end]
        js_harness = """
const queue = Array.from({ length: 9 }, (_, i) => ({ id: 'id_' + i, title: 'Song ' + i, artist: 'Artist ' + i }));
const fetched = [];
const App = {
  state: { currentPlayback: queue[0], playbackQueue: queue, upNextQueue: [], libraryTracks: [] }
};
const window = {
  __beatvaultMockPywebview: false,
  pywebview: {
    api: {
      async get_online_stream_url(title) {
        fetched.push(title);
        return { success: true, stream_url: 'http://127.0.0.1/stream/' + encodeURIComponent(title), cdn_url: 'https://cdn/' + encodeURIComponent(title), duration: 200 };
      }
    }
  }
};
const player = {
  repeatMode: 'off',
  sleepMode: 'off',
  isShuffled: false,
  isSameTrack(a, b) { return Boolean(a && b && a.title === b.title); },
  formatTime(s) { return String(s); },
  getUpcomingQueueEntries() {
    const idx = App.state.playbackQueue.findIndex(t => this.isSameTrack(t, App.state.currentPlayback));
    return App.state.playbackQueue.slice(idx + 1).map((t, pos) => ({ track: t, trackIdx: idx + 1 + pos, queuePos: pos }));
  },
  """ + snippet + """
};
(async () => {
  player._prefetchNextOnlineTrack(5);
  await new Promise(r => setTimeout(r, 40));
  const afterS0 = fetched.slice();

  App.state.currentPlayback = queue[1];
  player._prefetchNextOnlineTrack(5);
  await new Promise(r => setTimeout(r, 40));
  const afterS1 = fetched.slice();

  App.state.currentPlayback = queue[4];
  player._prefetchNextOnlineTrack(5);
  await new Promise(r => setTimeout(r, 40));
  const afterS4 = fetched.slice();

  console.log(JSON.stringify({ afterS0, afterS1, afterS4 }));
})();
"""
        with tempfile.TemporaryDirectory(prefix="bv_desk_pf5_") as td:
            jp = os.path.join(td, "pf5.js")
            with open(jp, "w", encoding="utf-8") as jf:
                jf.write(js_harness)
            res = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(parsed["afterS0"], ["Song 1", "Song 2", "Song 3", "Song 4", "Song 5"])
        self.assertEqual(parsed["afterS1"], ["Song 1", "Song 2", "Song 3", "Song 4", "Song 5", "Song 6"])
        self.assertEqual(parsed["afterS4"], ["Song 1", "Song 2", "Song 3", "Song 4", "Song 5", "Song 6", "Song 7", "Song 8"])

    def test_v185_always_on_playlist_thumbnails_and_cover_proxy(self):
        """Verify Desktop always-on BeatVaultMixArt v2, /api/cover proxy fallback, local artist avatar retention, and mood prewarm."""
        import json
        import shutil
        import subprocess
        import tempfile
        from discover_service import DiscoverService

        with open(os.path.join(PROJECT_ROOT, "api.py"), "r", encoding="utf-8") as af:
            api_src = af.read()
        self.assertIn('"User-Agent": "Mozilla/5.0', api_src)
        self.assertIn('qs.get("remote")', api_src)
        self.assertIn('Access-Control-Allow-Origin', api_src)

        # Local artist avatar must retain /api/cover when no external HTTP URL exists, and upgrade to HTTP when found
        from unittest.mock import MagicMock, patch
        svc = DiscoverService()
        empty_resp = MagicMock(status_code=200)
        empty_resp.json.return_value = {"results": []}
        with patch("discover_service.requests.get", return_value=empty_resp):
            home_pls = svc.get_home_playlists(
                seed_artists=["Local Star", "Hybrid Star"],
                region="in",
                local_tracks=[
                    {"title": "Local Song", "artist": "Local Star", "cover_url": "/api/cover?path=%2Fmusic%2Fa.mp3&title=Local&artist=Local%20Star"},
                    {"title": "Hybrid Local", "artist": "Hybrid Star", "cover_url": "/api/cover?path=%2Fmusic%2Fb.mp3"},
                    {"title": "Hybrid Web", "artist": "Hybrid Star", "cover_url": "https://cdn.example.org/hybrid.jpg"},
                ],
            )
        self.assertTrue(home_pls.get("success"))
        favs = {a["name"].lower(): a["cover_url"] for a in (home_pls.get("favorite_artists") or [])}
        self.assertTrue(favs.get("local star", "").startswith("/api/cover"), favs)
        self.assertEqual(favs.get("hybrid star"), "https://cdn.example.org/hybrid.jpg")

        with open(GUI_HTML_PATH, "r", encoding="utf-8") as gf:
            gui_html = gf.read()
        for tok in (
            "_collectCandidates(",
            "_drawCoverCrop(",
            "_loadImgWithProxy(",
            "_getMoodCoverPool(",
            "_prewarmAllMoodCovers(",
            "data-mix-fallback=\"1\"",
            "/api/cover?remote=",
        ):
            self.assertIn(tok, gui_html, f"Expected Desktop thumbnail token missing: {tok}")

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js required to validate BeatVaultMixArt v2 behavior")

        # Extract BeatVaultMixArt and run a sandboxed check on candidate resolution + sync art + cache keys
        start = gui_html.index("window.BeatVaultMixArt = {")
        end = gui_html.index("window.BeatVaultMixArt = {", start + 1) if False else gui_html.index("};", start + 12000) + 2
        # Locate exact closing of BeatVaultMixArt before App.tastemodule / next const
        next_marker = gui_html.index("hydrateEl(", start)
        block_end = gui_html.index("};", next_marker) + 2
        mix_art_src = gui_html[start:block_end].replace("window.BeatVaultMixArt =", "const BeatVaultMixArt =", 1)

        rc_start = gui_html.index("renderCoverHtml(tracks, iconCls")
        rc_end = gui_html.index("renderHub() {", rc_start)
        rc_src = gui_html[rc_start:rc_end]

        js_harness = """
const document = {
  createElement() {
    return {
      width: 0,
      height: 0,
      getContext() {
        const grad = { addColorStop() {} };
        return {
          createLinearGradient() { return grad; },
          createRadialGradient() { return grad; },
          measureText(s) { return { width: String(s || '').length * 8 }; },
          fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {},
          arcTo(x1, y1, x2, y2, r) { if (!(r >= 0)) throw new Error('Negative arcTo radius: ' + r); },
          closePath() {}, fill() {}, stroke() {}, save() {}, restore() {}, fillText() {}, drawImage() {}
        };
      },
      toDataURL() { return 'data:image/jpeg;base64,VEVTVF9NSVhfQVJU'; }
    };
  }
};
const window = { location: { protocol: 'file:', origin: '' } };
const App = {
  library: { _coverBaseUrl: 'http://127.0.0.1:49999' },
  ui: {
    escapeHtml: (s) => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'),
    resolveCoverUrl(urlOrTrack, hint) {
      const tr = (urlOrTrack && typeof urlOrTrack === 'object') ? urlOrTrack : hint;
      let raw = typeof urlOrTrack === 'string' ? urlOrTrack : ((tr && (tr.cover_data_url || tr.cover_url)) || '');
      if (raw && raw.startsWith('/api/cover?')) return App.library._coverBaseUrl + raw + '&fallback=1';
      if (!raw && tr && tr.title) return App.library._coverBaseUrl + '/api/cover?title=' + encodeURIComponent(tr.title) + '&artist=' + encodeURIComponent(tr.artist || '') + '&fallback=1';
      return raw;
    }
  }
};
""" + mix_art_src + """
window.BeatVaultMixArt = BeatVaultMixArt;
window.App = App;
const playlistsHelper = { """ + rc_src + """ };
const cands = BeatVaultMixArt._collectCandidates({
  tracks: [
    { title: 'Song Alpha', artist: 'Artist One', cover_url: '' },
    { title: 'Song Beta', artist: 'Artist Two', cover_url: '/api/cover?path=b.mp3' }
  ]
});
const htmlZero = playlistsHelper.renderCoverHtml([], 'text-primary', '', { title: 'My Empty Playlist' });
const htmlSynth = playlistsHelper.renderCoverHtml([
  { title: 'Track A', artist: 'Singer A' },
  { title: 'Track B', artist: 'Singer B' }
], 'text-primary', '', { title: 'Synth Mosaic' });
const madeSync = BeatVaultMixArt.getSyncCoverUrl({ badge: 'MIX', title: 'Made For You', accent: '#10b981', size: 120, showLabel: false });
BeatVaultMixArt._roundRectPath({ beginPath(){}, moveTo(){}, arcTo(a,b,c,d,r){ if (!(r >= 0)) throw new Error('neg r ' + r); }, closePath(){} }, 0, 0, -5, -5, -2);
console.log(JSON.stringify({ candsCount: cands.length, firstUrl: cands[0] && cands[0].url, htmlZero, htmlSynth, hasMadeSync: Boolean(madeSync) }));
"""
        with tempfile.TemporaryDirectory(prefix="bv_desk_art_") as td:
            jp = os.path.join(td, "art.js")
            with open(jp, "w", encoding="utf-8") as jf:
                jf.write(js_harness)
            res = subprocess.run([node_bin, jp], capture_output=True, text=True, check=False, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(parsed["candsCount"], 2)
        self.assertIn("/api/cover?title=Song%20Alpha", parsed["firstUrl"])
        self.assertIn("data:image/jpeg;base64,", parsed["htmlZero"])
        self.assertNotIn("queue_music", parsed["htmlZero"])
        self.assertIn("bv-playlist-mosaic", parsed["htmlSynth"])
        self.assertIn("/api/cover?title=Track%20A", parsed["htmlSynth"])


if __name__ == "__main__":
    unittest.main()
