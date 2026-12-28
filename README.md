<div align="center">

<img src="assets/icon_192.png" alt="BeatVault Logo" width="104" height="104" />

# BeatVault

**Cross-platform Spotify-grade music workspace, vault library, synced lyrics studio, and hi-fi audio downloader for Windows & Android.**

[![Windows Release Build](https://github.com/aadityashekhar321/BeatVault/actions/workflows/build-release.yml/badge.svg)](https://github.com/aadityashekhar321/BeatVault/actions/workflows/build-release.yml)
[![Android APK Build](https://github.com/aadityashekhar321/BeatVault/actions/workflows/build-android-apk.yml/badge.svg)](https://github.com/aadityashekhar321/BeatVault/actions/workflows/build-android-apk.yml)
[![Latest Release](https://img.shields.io/github/v/release/aadityashekhar321/BeatVault?display_name=tag&color=1db954&label=Latest%20Release)](https://github.com/aadityashekhar321/BeatVault/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Android-0ea5e9)](#platform-highlights)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[**Official Website**](https://beatvault-app.pages.dev/) · [**Download Center**](https://beatvault-app.pages.dev/downloads.html) · [**Documentation**](https://beatvault-app.pages.dev/docs.html) · [**Website Repo**](https://github.com/aadityashekhar321/BeatVault-Official-Website)

<br />

<img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/images/og-preview.png" alt="BeatVault v1.8.4 Desktop and Android Showcase" width="880" />

</div>

---

## Table of Contents

- [Overview](#overview)
- [What's New in v1.8.4](#whats-new-in-v184)
- [Visual Showcase](#visual-showcase)
- [Platform Highlights](#platform-highlights)
- [Windows Installer vs Portable & Security Verification](#windows-installer-vs-portable--security-verification)
- [Quick Start (Run from Source)](#quick-start-run-from-source)
- [Building Binaries Locally](#building-binaries-locally)
- [Verified Repository Architecture](#verified-repository-architecture)
- [Automated Test Suites](#automated-test-suites)
- [License](#license)

---

## Overview

**BeatVault** combines fast online streaming, smart vault duplicate detection, full playlist and track ingestion (Spotify links, Apple Music, direct URLs, and search), synchronized karaoke lyrics (`LRC` / `SYLT`), and studio-grade audio tooling across **Windows Desktop** (`PyWebView` + Python) and **Android** (`Kotlin` + `Chaquopy` Python + native audio bridge).

Every core workflow shares deterministic Python services and mirrors UX parity across desktop and mobile viewports—from region-aware Discovery feeds and real-time audio visualization to customizable 5-band equalization and seamless local library indexing.

---

## What's New in v1.8.4

Version **`v1.8.4`** (Android **`versionCode 191`**) ships synchronized stability, UX, packaging, and updater upgrades across both platforms:

- **Decluttered Synced Lyrics Stage (Desktop & Android):** Streamlined primary playback header while organizing Font Size, Spotlight/Focus mode, Auto-Scroll lock, Timestamps toggle, and millisecond (`±0.1s` / `±0.5s`) offset calibration into a clean collapsible **Tune** popover on Desktop and a **Tune** drawer on Android—paired with a floating **Back to live line** pill whenever you scroll manually.
- **Desktop Mini-Player / Picture-in-Picture (PiP) Fixes:** Fixed maximized window pinning so entering PiP unmaximizes cleanly, drags freely from any corner, and forces a crisp canvas repaint when restoring back to Normal mode.
- **In-Place Auto-Updater (`updater.py` + `api.py`):** Distinguishes **`installer`** vs **`portable`** execution modes, stages verified release payloads outside `%USERPROFILE%\Downloads`, silently runs in-place Inno Setup upgrades when installed, or atomically swaps portable `BeatVault.exe` and relaunches cleanly.
- **Windows Packaging & Provenance Hardening:**
  - Disabled UPX packing (`upx=False`) to eliminate heuristic antivirus false positives.
  - Embedded full PE `VSVersionInfo` metadata (`BeatVault`, `1.8.4`, `Aaditya Shekhar`) alongside an `asInvoker` Windows 10/11 application manifest.
  - Switched `BeatVault-Setup.exe` to bundle a pre-extracted **`--onedir`** payload (`dist/BeatVaultApp`) instead of a self-extracting one-file stub, avoiding temporary `%TEMP%\_MEI*` unpacking on every launch.
  - Added GitHub Build Provenance Attestation (`actions/attest-build-provenance@v2`) and CI Authenticode signing hook (`WINDOWS_PFX_BASE64`) in `.github/workflows/build-release.yml`.

---

## Visual Showcase

### Windows Desktop (`v1.8.4`)

| Ingest & Smart Queue | Track Inspector & Metadata |
| :---: | :---: |
| <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/desktop-ingest.webp" alt="BeatVault Desktop Ingest" width="440" /> | <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/desktop-inspector.webp" alt="BeatVault Desktop Inspector" width="440" /> |
| **Artwork & Live Audio Studio** | **Decluttered Synced Lyrics Stage** |
| <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/desktop-artwork.webp" alt="BeatVault Desktop Artwork Player" width="440" /> | <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/desktop-lyrics.webp" alt="BeatVault Desktop Synced Lyrics" width="440" /> |

### Android Mobile (`v1.8.4` · `versionCode 191`)

| Home & Discovery | Now Playing Artwork | Synced Lyrics & Tune Drawer | Settings & Vault Storage |
| :---: | :---: | :---: | :---: |
| <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/android-home.webp" alt="BeatVault Android Home" width="210" /> | <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/android-artwork.webp" alt="BeatVault Android Artwork" width="210" /> | <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/android-lyrics.webp" alt="BeatVault Android Lyrics" width="210" /> | <img src="https://raw.githubusercontent.com/aadityashekhar321/BeatVault-Official-Website/main/public/assets/screenshots/android-settings.webp" alt="BeatVault Android Settings" width="210" /> |

---

## Platform Highlights

| Capability | Windows Desktop | Android Mobile |
| :--- | :--- | :--- |
| **UI Runtime** | PyWebView Desktop Studio (`gui/index.html`) | WebView + Kotlin Native Shell (`mobile_gui/index.html`) |
| **Full-Track Streaming** | Instant full-length audio resolution (`stream_resolver.py`) | In-process HTTP range proxy (`mobile_server_bridge.py`) |
| **Ingestion & Metadata** | Spotify/URL playlists, ID3/FLAC artwork & tags (`downloader.py`) | Multi-format downloads + SAF & MediaStore export |
| **Synced Lyrics (`LRC`)** | Karaoke stage + Tune popover calibration & offset persistence | Touch drawer calibration + live scrolling resume pill |
| **Smart Vault Matching** | Fast normalized title/artist deduplication (`duplicate_detector.py`) | Indexed MediaStore & SAF cross-folder duplicate scan |
| **Updater Channel** | In-place Inno Setup or atomic portable swap (`updater.py`) | Android APK release tag matching & update check |

---

## Windows Installer vs Portable & Security Verification

### Choosing a Windows Distribution

| Package | Build Mode | Best For | Auto-Update Behavior |
| :--- | :--- | :--- | :--- |
| **`BeatVault-Setup.exe`** *(Recommended)* | `--onedir` bundled inside Inno Setup | Clean desktop/Start Menu install with zero `%TEMP%\_MEI*` unpacking | Downloads setup outside `Downloads` and upgrades silently in place |
| **`BeatVault.exe`** | `--onefile` standalone binary | USB drives or quick single-file portable runs | Stages verified replacement outside `Downloads` and atomically swaps + relaunches |

### Understanding Windows SmartScreen & Smart App Control

- **Unsigned Release Builds:** Open-source builds distributed without a commercial or foundation Authenticode certificate will show a **Windows Defender SmartScreen** prompt until reputation builds. On Windows 11 systems with **Smart App Control** set to Enforced (`VerifiedAndReputablePolicyState = 1`), unsigned standalone executables and Inno Setup temporary installers can be blocked directly with **`Error 4551`**.
- **CI Signing & Provenance:** `.github/workflows/build-release.yml` includes `actions/attest-build-provenance@v2` and is pre-wired for Authenticode signing via `WINDOWS_PFX_BASE64` (compatible with SignPath Foundation / Azure Trusted Signing).
- **Recommended Safe Workaround on Smart App Control PCs:** Run BeatVault directly from source using an officially signed Python runtime (`CN=Python Software Foundation`), e.g.:
  ```powershell
  pythonw.exe main.py
  ```
- **Verify Downloaded Checksums Before Running:**
  ```powershell
  Get-FileHash .\BeatVault-Setup.exe -Algorithm SHA256
  ```
  Compare the output against the release checksums published on [GitHub Releases](https://github.com/aadityashekhar321/BeatVault/releases) and the [Official Downloads Page](https://beatvault-app.pages.dev/downloads.html).

---

## Quick Start (Run from Source)

### Prerequisites

- **Python 3.11+** (recommended on Windows for PyWebView + `pythonw.exe` execution)
- **Git**

### Setup & Run

```powershell
# 1. Clone the repository
git clone https://github.com/aadityashekhar321/BeatVault.git
cd BeatVault

# 2. Install Python dependencies
python -m pip install -r requirements.txt

# 3. Launch Desktop Studio GUI (or use pythonw.exe main.py for console-free launch)
python main.py

# Optional: launch inside your system web browser instead of PyWebView
python main.py --browser
```

---

## Building Binaries Locally

Make sure dependencies in `requirements.txt` are installed (plus **Inno Setup 6** on Windows when compiling the installer):

```powershell
# Build Portable Single-File Executable (outputs dist/BeatVault.exe)
python -B build_exe.py

# Build --onedir Bundle + Inno Setup Installer (outputs dist/BeatVaultApp/ & dist/BeatVault-Setup.exe)
python -B build_installer.py
```

Both build scripts read version metadata dynamically via `version.py`, disable UPX packing (`upx=False`), and inject PE `VSVersionInfo` + `asInvoker` execution-level manifest data through `BeatVault.spec`.

---

## Verified Repository Architecture

```text
BeatVault/
├── main.py                              # Desktop entrypoint (PyWebView window, PiP & tray hooks, --browser mode)
├── api.py                               # Desktop Python backend bridge & settings/playback/library endpoints
├── updater.py                           # Release tag discovery, installer vs portable detection & in-place upgrade
├── downloader.py                        # Multi-source media download engine, ID3/FLAC tagging & FFmpeg orchestration
├── stream_resolver.py                   # Full-length audio stream resolution & retry fallbacks
├── discover_service.py                  # Region-aware charts, recommendations & smart auto-queue discovery
├── spotify_service.py                   # Spotify playlist, album & track metadata resolution
├── lyrics_service.py                    # Synced LRC/SYLT lyrics fetch, parsing & offset sync helpers
├── duplicate_detector.py                # Normalized title/artist vault deduplication engine
├── platform_service.py                  # OS integration, paths & storage helpers
├── tray_and_media_service.py            # System tray controls & desktop media key hooks
├── version.py                           # Single source of truth for application version
├── BeatVault.spec                       # Hardened PyInstaller spec (no-UPX, PE VSVersionInfo, manifest)
├── build_exe.py                         # Portable single-file Windows EXE builder
├── build_installer.py                   # --onedir + Inno Setup installer builder
├── run_tests.py                         # Desktop unified unittest runner (245 tests)
├── requirements.txt                     # Python package dependencies
├── assets/                              # App icons (icon.ico, icon.png, icon_192.png, icon_transparent.png)
├── gui/
│   └── index.html                       # Desktop Studio single-page frontend UI
├── installer/
│   └── BeatVault.iss                    # Inno Setup script packaging dist/BeatVaultApp (--onedir)
├── BeatVault-Android/
│   ├── app/src/main/assets/mobile_gui/
│   │   └── index.html                   # Android mobile WebView frontend UI
│   ├── app/src/main/python/
│   │   ├── android_api.py               # Android vault, SAF/MediaStore & playback API bridge
│   │   ├── mobile_server_bridge.py      # Local HTTP server & range streaming proxy
│   │   ├── ffmpeg_bridge.py             # Android FFmpeg processing & cancellation hooks
│   │   ├── discover_service.py          # Mobile discovery & smart queue parity module
│   │   ├── downloader.py                # Mobile download & tag pipeline
│   │   ├── duplicate_detector.py        # Mobile normalized duplicate detection
│   │   ├── lyrics_service.py            # Mobile LRC/SYLT sync engine
│   │   ├── platform_service.py          # Android storage & path helpers
│   │   ├── spotify_service.py           # Spotify metadata parser
│   │   ├── stream_resolver.py           # Full-track stream resolution for Android proxy
│   │   ├── updater.py                   # Android GitHub release APK checker
│   │   └── version.py                   # Android Python module version sync
│   └── tests/                           # Android Python test suite (39 tests)
└── .github/
    ├── scripts/generate_release_notes.py
    └── workflows/
        ├── build-release.yml            # Tagged Windows EXE + Setup build & artifact attestation
        └── build-android-apk.yml        # Signed Android release APK CI pipeline
```

---

## Automated Test Suites

Both Desktop and Android Python suites can be verified sequentially with zero external network reliance:

```powershell
# Desktop Test Suite (245 tests)
python -B run_tests.py

# Android Backend & UI Bridge Test Suite (39 tests)
cd BeatVault-Android
python -B -m unittest discover -s tests -v
```

Total automated verification coverage across both suites: **284 passing tests** (`245` Desktop + `39` Android).

---

## License

Released under the [MIT License](LICENSE) — Copyright (c) 2026 **Aaditya Shekhar**.
