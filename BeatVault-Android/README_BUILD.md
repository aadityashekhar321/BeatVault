# BeatVault Android (`.apk`) Build & Verification Guide

Isolated Native Android Studio / Gradle project for **BeatVault v1.8.5** (`versionCode 192`, `com.beatvault.android`), built inside `BeatVault-Android/` so Desktop BeatVault (`gui/index.html`, `api.py`, `main.py`, `downloader.py`) remains completely untouched.

## Architecture Summary
- **UI Layer:** Offline-capable HTTPS `WebView` (`WebViewAssetLoader` at `https://appassets.androidplatform.net/assets/mobile_gui/index.html`, zero cleartext HTTP or open loopback sockets) with Desktop feature parity: Spotify-style Playlist-First Home Hub (Favorite Artists, Inspired Artist Mixes, Top Charts, Daily Mixes, Fresh Radar, Moody Picks, Smart Vaults & Wrapped Insights), Discover, Ingest with `>100` track playlists + direct search, Inspector, Queue with `5`-song sliding-window background prefetch + `45s` gapless pre-buffer, Mobile Library, Artwork Vinyl Showcase + Audio Spectrum Visualizer + Synced Karaoke Lyrics, `BV-HEQ` 5-Band Studio Equalizer, and AMOLED Pure Black Studio Themes.
- **Embedded Python Engine:** `Chaquopy 17.2.0` running `Python 3.11` (`yt-dlp>=2026.12.12`, `mutagen`, `requests`) + in-process `BeatVaultLocalRouter` (`mobile_server_bridge.py` + `android_api.py` + `stream_resolver.py` + `updater.py`) with zero-download full-length online track streaming, `shouldInterceptRequest` HTTP `206 Partial Content` range audio streaming, `/api/cover` artwork extraction, multi-client HTTP `403` download recovery, and automatic `android-v*` release update notifications.
- **Native JNI Audio Transcoding:** `dev.ffmpegkit-maintained:ffmpeg-kit-audio:8.1.9` invoked via JNI (`AndroidHostBridge.kt`), avoiding Android 10–15 `W^X` SELinux subprocess blocks.
- **Storage & OS Integration:** Scoped `MediaStore` export + custom Android SAF folder picker (`ACTION_OPEN_DOCUMENT_TREE`) & quick `Music/` presets (`StorageHelper.kt`), MediaSession lockscreen playback controls (`MediaPlaybackService.kt`), background Foreground Service notifications with Cancel (`DownloadForegroundService.kt`), native Android `ACTION_SEND` share-link ingest, hardware Back handling, and `FileProvider` track sharing.

## Gradle & SDK Stack
- Android Gradle Plugin: `8.7.3` (`build.gradle.kts`)
- Kotlin Android Plugin: `1.9.24`
- Chaquopy Plugin: `17.2.0` (`Python 3.11`)
- Gradle Distribution: `8.9` (`gradle/wrapper/gradle-wrapper.properties`)
- SDK Targets: `minSdk = 24`, `targetSdk = 35`, `compileSdk = 35`, Java `17`
- ABIs: `armeabi-v7a`, `arm64-v8a`, `x86_64`

## Building the Binary `.apk`

### Option A: Android Studio (Recommended)
1. Open **Android Studio** -> **Open** -> select this `BeatVault-Android` folder.
2. Wait for Gradle Sync (downloads Android SDK 35 components, Chaquopy 17.2.0, Python 3.11 wheels, and `ffmpeg-kit-audio:8.1.9`).
3. Click **Build -> Build Bundle(s) / APK(s) -> Build APK(s)** (or click **Run** to install directly on your USB-connected / Wi-Fi ADB phone).
4. Generated APK path:
   `app/build/outputs/apk/debug/app-debug.apk`

### Option B: Command Line (Windows with JDK 17 + Android SDK 35 + Gradle)
If you install JDK 17 and Google's `android` CLI / Android SDK (`platforms;android-35`, `build-tools;35.0.0`):
```powershell
cd "C:\Users\aadit\Desktop\Website Projects\BeatVault\BeatVault-Android"
gradle wrapper --gradle-version 8.9
.\gradlew.bat assembleDebug
```

## Offline Backend & UI Integrity Tests
Run all `57` Python unit and local HTTP integration tests (`tests/test_android_backend.py`) without requiring an Android device:
```powershell
cd "C:\Users\aadit\Desktop\Website Projects\BeatVault\BeatVault-Android"
python -B -m unittest discover -s tests -v
```

## Persistent CI Release Signing (Optional GitHub Secrets)
Configure these four repository secrets in **GitHub -> Settings -> Secrets and variables -> Actions** so every CI build outputs a consistently signed `com.beatvault.android` Release APK (`assembleRelease`, zero in-place signature conflicts across updates):
- `ANDROID_KEYSTORE_BASE64`: Base64-encoded `.p12` / `.jks` keystore file
- `ANDROID_KEYSTORE_PASSWORD`: Keystore password
- `ANDROID_KEY_ALIAS`: Signing key alias (e.g. `beatvault`)
- `ANDROID_KEY_PASSWORD`: Key password

Official Website: [beatvault-app.pages.dev](https://beatvault-app.pages.dev/) • Website Repo: [BeatVault-Official-Website](https://github.com/aadityashekhar321/BeatVault-Official-Website)
