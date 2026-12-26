<div align="center">

<img src="assets/icon.png" width="110" height="110" alt="BeatVault Logo" />

# BeatVault

**Multi-Platform Music Downloader, Synced Lyrics Workstation & Native Android App**

[![Website](https://img.shields.io/badge/Website-beatvault--app.pages.dev-63539B?style=flat-square&logo=cloudflarepages)](https://beatvault-app.pages.dev/)
[![Windows Release](https://img.shields.io/badge/Windows-v1.8.3-10b981?style=flat-square&logo=github)](https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.8.3)
[![Android Release](https://img.shields.io/badge/Android-v1.8.3-3198DC?style=flat-square&logo=android)](https://github.com/aadityashekhar321/BeatVault/releases/tag/android-v1.8.3)
[![Platforms](https://img.shields.io/badge/Platforms-Windows%20%7C%20Android-0078D6?style=flat-square)](https://github.com/aadityashekhar321/BeatVault/actions)
[![Tests](https://img.shields.io/badge/Tests-267%2F267%20Passing-1DB954?style=flat-square&logo=checkmarx)](#tests)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[Official Website](https://beatvault-app.pages.dev/) • [Website Repo](https://github.com/aadityashekhar321/BeatVault-Official-Website) • [Quick Start](#quick-start) • [Features](#features) • [Android App](#android-app-apk) • [Shortcuts](#keyboard-shortcuts) • [Tests](#tests)

</div>

---

## Official Website

- **Live Website:** [https://beatvault-app.pages.dev/](https://beatvault-app.pages.dev/)
- **Website Source Repository:** [https://github.com/aadityashekhar321/BeatVault-Official-Website](https://github.com/aadityashekhar321/BeatVault-Official-Website)

---

## Features

- **Home Dashboard & Weighted Personalized Mix (`v1.8.3`):** Personalized **Home** dashboard with dynamic greeting, offline mode priority banner (surfacing Vault & Playlists first when disconnected), **Recently Played**, high-precision **Made For You** engine (`DiscoverService` multi-signal weighting for Favorites, Custom Playlists, Recent Plays, Vault Library & collaborator expansion, canonical fuzzy dedupe, anti-noise filtering, per-card `match_reason` pills, and rotating **Refresh Mix** / **Play Mix** controls), clickable Home pills, inline **Region Switcher**, and 2×2 playlist artwork mosaics.
- **Real-Time Apple Music Charts & Discover Spotlight (`v1.8.3`):** Real-time **Apple Music Most-Played** charts across **India (`in`)**, **Global / US (`us`)**, **UK (`gb`)**, **Korea (`kr`)**, and **Japan (`jp`)**, localized genre filters (**Desi & Bollywood**, **Pop**, **Hip-Hop**, **Lo-Fi**, **Workout**, **Electronic**, **Rock**, **R&B**), featured **#1 Chart-Topper Spotlight** banner (without duplicating #1 in the track rows), `force_refresh` & clean `empty_results` handling, Top-3 podium badges, **+ Save Playlist** & **Play Next** actions, and batch duration hydration.
- **Persistent Custom Playlists, Up Next Queue & Live Online Spectrum 5-Band EQ (`v1.8.3`):** Dedicated **Playlists** tab (Desktop) & filter pane (Mobile) with 2×2 collage covers (filtering out fallback icons), persistent delete tombstone protection, drag-and-drop track reordering, Undo-on-remove toasts, clickable & draggable **Queued by You** + **Up Next** queues with **Save Queue as Playlist**, and **5-Band Web Audio Equalizer** featuring an integrated `AnalyserNode` (`fftSize = 512`, logarithmic frequency mapping) driving live beat-reactive FFT spectrum bars & artwork halos on full-length online `/api/online_stream` songs as well as offline Vault audio.
- **Multi-Platform Ingest & Full Playlists:** Load full playlists of any size (`>100` tracks via Spotify Pathfinder & Apple Music expansion + 5-min cache) from **Spotify**, **YouTube / YouTube Music**, **Apple Music**, and **SoundCloud**, or search tracks directly by name.
- **Full-Length Online Playback Without Downloading:** Stream complete songs on demand directly from Discover, Home, Playlists, or Inspector without writing audio files to disk (`OnlineStreamResolver` with progressive non-HLS `m4a`/`webm` extraction, HTTP `Range` preflight fallback, 30-min cache, background next-track prefetch, and 30s fallback on Desktop `v1.8.3` & Android `v1.8.3`).
- **Studio Audio, Duration-Calibrated Lyrics & Metadata:** Powered by `yt-dlp` and `FFmpeg` (`128` / `192` kbps Recommended / `320` kbps MP3 on Desktop; MP3 & FLAC lossless on Android), writing ID3v2.3 / FLAC tags (`TIT2`, `TPE1`, `TALB`, empty-desc `USLT`, binary `SYLT`, `TXXX:LYRICS`/`SYNCEDLYRICS`, `.lrc` with intro-silence calibration) and embedded cover artwork via Mutagen.
- **Artwork Showcase & 60Hz Synced Lyrics:** Rotating vinyl artwork view with audio-reactive halo, HiDPI canvas visualizer (`Studio Bars` / `Mirror Wave` / `Vinyl Halo`) supporting HTTP loopback & online CORS streams, slide-over Up Next Queue drawer, Sleep Timer, Open File Location shortcut, Spotlight Focus karaoke mode, crisp un-blurred plain lyrics fallback, and `-0.5s` / `-0.1s` / `+0.1s` / `+0.5s` **Save-to-file** LRC calibration controls.
- **Queue, Library & Duplicate Protection:** Parallel downloads (`1x–4x`), live bandwidth & ETA, unified Pause/Resume & per-track cancel controls, Auto-Skip Duplicates forwarding, **Favorites / Lossless FLAC / Synced Lyrics** Library filters, and cached whole-word + ID3 fuzzy duplicate detection.
- **Single-Source Settings & Themes:** Unified audio format, bitrate, folder location (`os.makedirs` creation on save + Enter-to-commit on Desktop; persistent 3-mode **Public Music / Custom SAF Folder / Private App Vault** on Android), naming template, cache cleanup, SHA-256 verified auto-updates (`v*` / `android-v*`), and 4 studio accent themes (**Sonic Green**, **Cyber Cyan**, **Neon Purple**, **Sunset Amber**) persist reliably across restarts.
- **Context-Aware Loading System (`BV-HEQ`):** Unified **Harmonic Equalizer** micro-bars (Ingest fetch, vault duplicate scan, update check, audio buffering, dual-accent FFmpeg transcoding) paired with **OKLab Semantic Track Skeletons**, GPU-composited `scaleX` progress rails, `150ms` defer / `300ms` min-dwell anti-flicker hysteresis, `visibilitychange` power throttling, `prefers-reduced-motion`, and live ARIA announcements across Desktop & Android.
- **Native Android `.apk` (`BeatVault-Android/`):** Offline-capable WebView UI backed by Chaquopy Python 3.11 + `ffmpeg-kit-audio` JNI, persistent Play Protect-compliant Release signing (`com.beatvault.android`), multi-client HTTP `403` download recovery, dynamic Wi-Fi-only download guard, native Android clipboard paste bridge, sticky bottom Download CTA & whole-row selection in Inspect, MediaSession lockscreen playback, share-link ingest (`ACTION_SEND`), and in-app update alerts.

---

## Quick Start

### Windows Desktop
Download **`BeatVault-Setup.exe`** or portable **`BeatVault.exe`** from [GitHub Releases (`v1.8.3`)](https://github.com/aadityashekhar321/BeatVault/releases/tag/v1.8.3) or the [Official Website](https://beatvault-app.pages.dev/downloads.html), or run from source:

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

- **Separate Releases & In-App Updates:** Signed Android APKs (`BeatVault-v1.8.3-android.apk`) publish under dedicated **`android-v*`** tags (e.g. `android-v1.8.3`) in [GitHub Releases](https://github.com/aadityashekhar321/BeatVault/releases) whenever `BeatVault-Android/` changes on `main` or an `android-v*` tag is pushed (Windows builds use `v*` tags separately, e.g. `v1.8.3`). The Android app automatically checks `android-v*` releases and alerts you when a newer build is ready.
- **Local Studio Build:** Open [`BeatVault-Android/`](BeatVault-Android/README_BUILD.md) in Android Studio and run **Build -> Build APK(s)**.
- **3-Mode Save Location in Settings:** Choose **Public Music Folder (`Music/` presets)**, **Custom Phone / SD Folder (`ACTION_OPEN_DOCUMENT_TREE` SAF)**, or **Private App Vault Only** centrally inside **Settings** (persisted cleanly across restarts).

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
├── platform_service.py             # Spotify, YouTube, Apple Music & SoundCloud extractors
├── spotify_service.py              # Keyless Spotify embed + >100 pagination scraper
├── discover_service.py             # Regional charts, personalized recommendations & playlists.json store
├── stream_resolver.py              # Zero-download progressive HTTPS online stream resolver
├── downloader.py                   # Concurrent worker & FFmpeg/Mutagen pipeline
├── duplicate_detector.py           # Local vault scanner & fuzzy duplicate detection
├── lyrics_service.py               # LRCLIB synced lyrics (.lrc & ID3 USLT)
├── tray_and_media_service.py       # Windows system tray & global media keys
├── updater.py                      # GitHub release check (semver + CI build marker) & downloader
├── version.py                      # Central release metadata (v1.8.3)
├── gui/index.html                  # Desktop Obsidian Sonic GUI (v1.8.3 + offline Tailwind bundle)
├── BeatVault-Android/              # Standalone native Android (.apk, v1.8.3) project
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
| `test_api_settings.py` | 30 | Settings persistence, path validation, strict regional charts, `force_refresh`/`empty_results`, Playlists JSON store, CORS |
| `test_downloader.py` | 20 | Parallel queue, auto-skip forwarding, pause/resume, cancel isolation, duration/album tagging |
| `test_duplicate_detector.py` | 34 | Multi-format scanning, indexed cache lookup, ID3 inspection, whole-word fuzzy matching |
| `test_lyrics_service.py` | 28 | LRCLIB ranked search, `[offset:]` calibration, `SYLT`/`USLT`/FLAC embedding & persistent offset saving |
| `test_platform_service.py` | 38 | Platform detection & Spotify/YouTube/Apple/SoundCloud parsers (>100 pagination) |
| `test_updater.py` | 18 | Semver, SHA-256 asset verification, HTML rejection, deduplicated checks & Windows GitHub release check |
| `test_gui_integration.py` | 59 | Desktop GUI v1.8.3 Home/Discover/Playlists tab/Library/Player EQ live FFT spectrum (`fftSize=512`) & offline UX |
| `test_stream_resolver.py` | 6 | Zero-download online stream resolution, non-HLS selection, TTL caching, 403 fallback, coalescing & UI checks |
| `test_android_backend.py` | 34 | Android v1.8.3 Chaquopy API, live FFT spectrum (`fftSize=512`), Home/Discover/Playlists UX, 3-mode storage & updates |
| **Total** | **267** | **100% Passing** |

---

## Legal & License

BeatVault is intended strictly for personal archival using publicly available metadata and streams without bypassing DRM. Licensed under the [MIT License](LICENSE).
