<div align="center">

<img src="assets/icon.png" width="110" height="110" alt="BeatVault Logo" />

# BeatVault

**Multi-Platform Music Downloader, Synced Lyrics Workstation & Native Android App**

[![Website](https://img.shields.io/badge/Website-beatvault--app.pages.dev-63539B?style=flat-square&logo=cloudflarepages)](https://beatvault-app.pages.dev/)
[![Windows Release](https://img.shields.io/badge/Windows-v1.7.6-10b981?style=flat-square&logo=github)](https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.7.6)
[![Android Release](https://img.shields.io/badge/Android-v1.7.8-3198DC?style=flat-square&logo=android)](https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.7.8)
[![Platforms](https://img.shields.io/badge/Platforms-Windows%20%7C%20Android-0078D6?style=flat-square)](https://github.com/aadityashekhar321/BeatVault/actions)
[![Tests](https://img.shields.io/badge/Tests-209%2F209%20Passing-1DB954?style=flat-square&logo=checkmarx)](#tests)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[Official Website](https://beatvault-app.pages.dev/) • [Website Repo](https://github.com/aadityashekhar321/BeatVault-Official-Website) • [Quick Start](#quick-start) • [Features](#features) • [Android App](#android-app-apk) • [Shortcuts](#keyboard-shortcuts) • [Tests](#tests)

</div>

---

## Official Website

- **Live Website:** [https://beatvault-app.pages.dev/](https://beatvault-app.pages.dev/)
- **Website Source Repository:** [https://github.com/aadityashekhar321/BeatVault-Official-Website](https://github.com/aadityashekhar321/BeatVault-Official-Website)

---

## Features

- **Multi-Platform Ingest & Full Playlists:** Load full playlists of any size (`>100` tracks via Spotify Pathfinder & Apple Music expansion + 5-min cache) from **Spotify**, **YouTube / YouTube Music**, **Apple Music**, and **SoundCloud**, or search tracks directly by name.
- **Full-Song Live Streaming Without Downloading:** Stream complete, full-length audio for any un-downloaded playlist or search track directly via HTTP Range proxies (`/live_stream` on Desktop, HTTPS `WebViewAssetLoader` `/api/remote_stream` on Android) without saving files to your Music vault.
- **Studio Audio & Metadata:** Powered by `yt-dlp` and `FFmpeg` (`128` / `192` kbps Recommended / `320` kbps MP3 & FLAC lossless), writing ID3v2.3 / FLAC tags and embedded cover artwork via Mutagen.
- **Artwork Showcase & Synced Lyrics:** Rotating vinyl artwork view with audio-reactive halo, HiDPI canvas visualizer (`Studio Bars` / `Mirror Wave` / `Vinyl Halo`) supporting HTTP loopback streams, slide-over Up Next Queue drawer, Sleep Timer, Open File Location shortcut, Spotlight Focus karaoke mode, and `-0.5s` / `+0.5s` LRC sync offset controls.
- **Queue & Duplicate Protection:** Parallel downloads (`1x–4x`), live bandwidth & ETA, Pause / Resume / Cancel controls, and fuzzy multi-format duplicate scanning.
- **Persistent Settings & Themes:** Format, bitrate, folder location, naming template, switches, auto-update alerts (`v*` / `android-v*`), and 4 studio accent themes (**Sonic Green**, **Cyber Cyan**, **Velvet Violet**, **Sunset Amber**) persist cleanly across restarts.
- **Native Android `.apk` (`BeatVault-Android/`):** Offline-capable WebView UI backed by Chaquopy Python 3.11 + `ffmpeg-kit-audio` JNI, persistent Play Protect-compliant Release signing (`com.beatvault.android`), multi-client HTTP `403` download recovery, Wi-Fi-only download guard, MediaSession lockscreen playback + hardware volume support, background notifications, share-link ingest (`ACTION_SEND`), in-app update alerts, and a **custom phone folder picker** (Android SAF folder browser + `Music/` presets).

---

## Quick Start

### Windows Desktop
Download **`BeatVault-Setup.exe`** or portable **`BeatVault.exe`** from [GitHub Releases (`v1.7.6`)](https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.7.6) or the [Official Website](https://beatvault-app.pages.dev/downloads.html), or run from source:

```powershell
git clone https://github.com/aadityashekhar321/BeatVault.git
cd BeatVault
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

Pass `python main.py --browser --port 8080` to launch in browser fallback mode, or build executables locally with `python build_exe.py` / `python build_installer.py`.

---

## Android App (`.apk`)

The standalone Kotlin + Chaquopy project lives inside [`BeatVault-Android/`](BeatVault-Android/README_BUILD.md), isolated from the Windows desktop codebase:

- **Separate Releases & In-App Updates:** Signed Android APKs (`BeatVault-v1.7.8-android.apk`) publish under dedicated **`android-v*`** tags (e.g. `android-v1.7.8`) in [GitHub Releases](https://github.com/aadityashekhar321/BeatVault/releases) whenever `BeatVault-Android/` changes on `main` or an `android-v*` tag is pushed (Windows builds use `v*` tags separately, e.g. `v1.7.6`). The Android app automatically checks `android-v*` releases and alerts you when a newer build is ready.
- **Local Studio Build:** Open [`BeatVault-Android/`](BeatVault-Android/README_BUILD.md) in Android Studio and run **Build -> Build APK(s)**.
- **Custom Save Location:** Pick any folder on your phone (`Download/`, `Music/`, Documents, or SD card) using Android's system folder picker (`ACTION_OPEN_DOCUMENT_TREE`) or quick `Music/` presets inside **Settings**, **Inspector**, or **Library**.

---

## Keyboard Shortcuts

Windows Desktop player & studio shortcuts *(on Android, playback uses your device hardware volume buttons and system media controls)*:

| Shortcut | Action |
| :--- | :--- |
| <kbd>Space</kbd> | Play / Pause audio |
| <kbd>→</kbd> / <kbd>←</kbd> | Seek forward / backward 5 seconds |
| <kbd>M</kbd> | Mute / Unmute |
| <kbd>L</kbd> | Toggle Synced Lyrics overlay |
| <kbd>A</kbd> | Toggle Artwork Showcase overlay |
| <kbd>Q</kbd> | Toggle Up Next Queue drawer (inside player) |
| <kbd>Ctrl</kbd> + <kbd>F</kbd> or <kbd>/</kbd> | Focus search / URL input |
| <kbd>Ctrl</kbd> + <kbd>K</kbd> | Focus global search bar |
| <kbd>Esc</kbd> | Close active modal / lyrics drawer |

---

## Project Structure

```text
BeatVault/
├── main.py                         # PyWebView desktop entrypoint & local bridge
├── api.py                          # Desktop IPC API & settings persistence
├── stream_service.py               # Live full-song stream resolver & TTL token cache
├── platform_service.py             # Spotify, YouTube, Apple Music & SoundCloud extractors
├── spotify_service.py              # Keyless Spotify embed + >100 pagination scraper
├── downloader.py                   # Concurrent worker & FFmpeg/Mutagen pipeline
├── duplicate_detector.py           # Local vault scanner & fuzzy duplicate detection
├── lyrics_service.py               # LRCLIB synced lyrics (.lrc & ID3 USLT)
├── tray_and_media_service.py       # Windows system tray & global media keys
├── updater.py                      # GitHub release check (semver + CI build marker) & downloader
├── version.py                      # Central release metadata (v1.7.6)
├── gui/index.html                  # Desktop Obsidian Sonic GUI
├── BeatVault-Android/              # Standalone native Android (.apk) project
├── .github/workflows/              # CI release (.exe) & Android APK build workflows
├── installer/BeatVault.iss         # Inno Setup script
└── tests/                          # Desktop unit & integration test suite
```

---

## Tests

```powershell
python run_tests.py
python -B -m unittest discover -s BeatVault-Android/tests -v
```

| Test Module | Tests | Scope |
| :--- | :---: | :--- |
| `test_api_settings.py` | 23 | Settings persistence, path validation, independent LRC saving, concurrency clamping |
| `test_downloader.py` | 16 | Parallel queue, pause/resume, cancel cleanup, duration matching |
| `test_duplicate_detector.py` | 30 | Multi-format scanning, ID3 inspection, fuzzy matching |
| `test_lyrics_service.py` | 21 | LRCLIB client, `.lrc` generation, ID3 `USLT` embedding |
| `test_platform_service.py` | 38 | Platform detection & Spotify/YouTube/Apple/SoundCloud parsers (>100 pagination) |
| `test_updater.py` | 14 | Semver, same-version CI build marker detection & Windows GitHub release check |
| `test_gui_integration.py` | 50 | Desktop GUI, Full-Song Live Streaming, Artwork/Karaoke & backend IPC integration checks |
| `test_android_backend.py` | 17 | Android Chaquopy API, Live Streaming Relay, >100 pagination, SAF picker, FFmpegKit, HTTP 206 & update checks |
| **Total** | **209** | **100% Passing** |

---

## Legal & License

BeatVault is intended strictly for personal archival using publicly available metadata and streams without bypassing DRM. Licensed under the [MIT License](LICENSE).
