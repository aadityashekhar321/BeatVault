<div align="center">

<img src="assets/icon.png" width="110" height="110" alt="BeatVault Logo" />

# BeatVault

**Multi-Platform Music Downloader, Synced Lyrics Workstation & Mobile PWA Companion**

[![Release](https://img.shields.io/badge/Release-v1.6.9--stable-10b981?style=flat-square&logo=github)](https://github.com/aadityashekhar321/BeatVault/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%7C%2011-0078D6?style=flat-square&logo=windows)](https://github.com/aadityashekhar321/BeatVault/releases/latest)
[![Tests](https://img.shields.io/badge/Tests-190%2F190%20Passing-1DB954?style=flat-square&logo=checkmarx)](#-tests)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[Quick Start](#-quick-start) • [Features](#-features) • [Mobile Companion](#-mobile-companion) • [Shortcuts](#-keyboard-shortcuts) • [Tests](#-tests)

</div>

---

## Features

- **Multi-Platform Ingest:** Import playlists, albums, and tracks from **Spotify**, **YouTube / YouTube Music**, **Apple Music**, and **SoundCloud** with no API keys required.
- **Audio & Metadata Tagging:** Downloads and transcodes via `yt-dlp` and static `FFmpeg` (`128` / `192` / `320` kbps MP3 & FLAC support), embedding cover artwork (`APIC`) and ID3 tags (`TIT2`, `TPE1`, `TALB`, `USLT`) with Mutagen.
- **Synced Karaoke Lyrics:** Fetches timed lyrics from LRCLIB, exports `.lrc` sidecar files, and provides tap-to-seek playback inside the desktop & mobile lyrics drawer.
- **Queue & Duplicate Protection:** Configurable `1x–4x` concurrent downloads, live pause/resume/cancel controls, and multi-format duplicate scanning (`mp3`, `flac`, `m4a`, `wav`, `ogg`, `opus`, `aac`) with fuzzy matching.
- **Auto-Persisting Studio Settings & Themes:** Changes to bitrate, destination folder, filename template, concurrency, toggles, and all 4 accent themes (**Sonic Green**, **Cyber Cyan**, **Neon Purple**, **Sunset Amber**) persist in `%APPDATA%\BeatVault\settings.json`.
- **Desktop Integration:** Windows Media Session controls, system tray controls, visibility-aware canvas audio visualizer, and GitHub release auto-updater.
- **Mobile PWA Companion:** Serve `mobile/` on your local Wi-Fi (`:8080`) with instant QR pairing and offline Service Worker caching.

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

## Mobile Companion

Run the local LAN server from the project root and scan the printed QR code on any phone connected to the same Wi-Fi network:

```powershell
python mobile/mobile_server.py
```

Opens at `http://<your-local-ip>:8080` and supports **"Add to Home Screen"** PWA installation.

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
├── mobile/                     # Mobile PWA Companion & LAN server
├── installer/BeatVault.iss     # Inno Setup script
└── tests/                      # Automated unit & integration test suite
```

---

## Tests

```powershell
python run_tests.py
```

| Test Module | Tests | Scope |
| :--- | :---: | :--- |
| `test_api_settings.py` | 17 | Settings persistence, concurrency clamping, IPC validation |
| `test_downloader.py` | 15 | Parallel queue, pause/resume, cancel cleanup, duration matching |
| `test_duplicate_detector.py` | 30 | Multi-format scanning, ID3 inspection, fuzzy matching |
| `test_lyrics_service.py` | 19 | LRCLIB client, `.lrc` generation, ID3 `USLT` embedding |
| `test_platform_service.py` | 31 | Platform detection & Spotify/YouTube/Apple/SoundCloud parsers |
| `test_updater.py` | 8 | Semver comparison & GitHub releases check |
| `test_mobile_gui_integration.py` | 70 | Desktop GUI & Mobile PWA integration checks |
| **Total** | **190** | **100% Passing** |

---

## Legal & License

BeatVault is intended strictly for personal and educational archival using publicly available metadata and streams without bypassing DRM. Licensed under the [MIT License](LICENSE).
