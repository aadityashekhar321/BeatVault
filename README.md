<div align="center">

<img src="assets/icon.png" width="110" height="110" alt="BeatVault Logo" />

# BeatVault

**Multi-Platform Music Downloader, Synced Lyrics Workstation & Native Android App**

[![Release](https://img.shields.io/badge/Release-v1.6.9--stable-10b981?style=flat-square&logo=github)](https://github.com/aadityashekhar321/BeatVault/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Android-0078D6?style=flat-square)](https://github.com/aadityashekhar321/BeatVault/releases/latest)
[![Tests](https://img.shields.io/badge/Tests-Passing-1DB954?style=flat-square&logo=checkmarx)](#-tests)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[Quick Start](#-quick-start) • [Features](#-features) • [Android APK](#-android-apk) • [Shortcuts](#-keyboard-shortcuts) • [Tests](#-tests)

</div>

---

## Features

- **Multi-Platform Ingest:** Import playlists, albums, and tracks from **Spotify**, **YouTube / YouTube Music**, **Apple Music**, and **SoundCloud** with no API keys required.
- **Audio & Metadata Tagging:** Downloads and transcodes via `yt-dlp` and static `FFmpeg` (`128` / `192` / `320` kbps MP3 & FLAC support), embedding cover artwork (`APIC`) and ID3 tags (`TIT2`, `TPE1`, `TALB`, `USLT`) with Mutagen.
- **Synced Karaoke Lyrics:** Fetches timed lyrics from LRCLIB, exports `.lrc` sidecar files, and provides tap-to-seek playback inside the desktop & mobile lyrics drawer.
- **Queue & Duplicate Protection:** Configurable `1x–4x` concurrent downloads, live pause/resume/cancel controls, and multi-format duplicate scanning (`mp3`, `flac`, `m4a`, `wav`, `ogg`, `opus`, `aac`) with fuzzy matching.
- **Auto-Persisting Studio Settings & Themes:** Changes to bitrate, destination folder, filename template, concurrency, toggles, and all 4 accent themes (**Sonic Green**, **Cyber Cyan**, **Neon Purple**, **Sunset Amber**) persist in `%APPDATA%\BeatVault\settings.json`.
- **Desktop Integration:** Windows Media Session controls, system tray controls, visibility-aware canvas audio visualizer, and GitHub release auto-updater.
- **Native Android App (`BeatVault-Android/`):** Standalone Kotlin + Chaquopy + FFmpegKit `.apk` with custom phone folder picker (SAF & MediaStore `Music/`), offline vault streaming, artwork showcase, and synced lyrics.

---

## Quick Start

### Windows Binary (No Setup Required)
Download **`BeatVault-Setup.exe`** (Windows Installer) or **`BeatVault.exe`** (Portable) from [GitHub Releases](https://github.com/aadityashekhar321/BeatVault/releases/latest). Static FFmpeg binaries are bundled.

### Run from Source
```powershell
git clone https://github.com/aadityashekhar321/BeatVault.git
cd BeatVault
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```
*(Or launch on Windows with `.\run_beatvault.bat`.)*

### Build Executables
```powershell
python build_exe.py        # Portable: dist/BeatVault.exe
python build_installer.py  # Installer: dist/BeatVault-Setup.exe
```

---

## Android APK

Standalone native Android project lives cleanly in [`BeatVault-Android/`](BeatVault-Android/README_BUILD.md). Pushing changes under `BeatVault-Android/` triggers `.github/workflows/build-android-apk.yml` to compile `BeatVault-v1.6.9-android-debug.apk`.

---

## Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| <kbd>Space</kbd> | Play / Pause audio |
| <kbd>→</kbd> / <kbd>←</kbd> | Seek forward / backward 5 seconds |
| <kbd>M</kbd> | Mute / Unmute |
| <kbd>L</kbd> | Toggle Synced Lyrics drawer |
| <kbd>Ctrl</kbd> + <kbd>F</kbd> or <kbd>/</kbd> | Focus search / URL input |
| <kbd>Ctrl</kbd> + <kbd>K</kbd> | Focus global search bar |
| <kbd>Esc</kbd> | Close active modal / lyrics drawer |

---

## Project Structure

```text
BeatVault/
├── main.py                     # PyWebView desktop entrypoint & local server bridge
├── api.py                      # Python-JS IPC API & settings persistence
├── platform_service.py         # Spotify, YouTube, Apple Music & SoundCloud extractors
├── spotify_service.py          # Keyless Spotify embed metadata scraper
├── downloader.py               # Concurrent download worker & FFmpeg/Mutagen pipeline
├── duplicate_detector.py       # Local folder scanner & fuzzy duplicate detection
├── lyrics_service.py           # LRCLIB synced lyrics (.lrc & ID3 USLT)
├── tray_and_media_service.py   # Windows system tray & global media keys
├── updater.py                  # GitHub release check & asset downloader
├── version.py                  # Central release metadata (v1.6.9)
├── gui/index.html              # Desktop Obsidian Sonic GUI
├── BeatVault-Android/          # Standalone native Android (.apk) project
├── installer/BeatVault.iss     # Inno Setup script
└── tests/                      # Automated unit & integration test suite
```

---

## Tests

```powershell
python run_tests.py
python -B -m unittest discover -s BeatVault-Android/tests -v
```

| Test Module | Scope |
| :--- | :--- |
| `test_api_settings.py` | Settings persistence, concurrency clamping, IPC validation |
| `test_downloader.py` | Parallel queue, pause/resume, cancel cleanup, duration matching |
| `test_duplicate_detector.py` | Multi-format scanning, ID3 inspection, fuzzy matching |
| `test_lyrics_service.py` | LRCLIB client, `.lrc` generation, ID3 `USLT` embedding |
| `test_platform_service.py` | Platform detection & Spotify/YouTube/Apple/SoundCloud parsers |
| `test_updater.py` | Semver comparison & GitHub releases check |
| `test_gui_integration.py` | Desktop GUI, Artwork/Karaoke & backend IPC integration checks |
| `BeatVault-Android/tests/` | Android Chaquopy API, SAF folder picker, FFmpegKit & HTTP 206 checks |

---

## Legal & License

BeatVault is intended strictly for personal and educational archival using publicly available metadata and streams without bypassing DRM. Licensed under the [MIT License](LICENSE).
