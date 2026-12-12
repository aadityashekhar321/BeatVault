# Keep Chaquopy Python bridge classes
-keep class com.chaquo.python.** { *; }
-dontwarn com.chaquo.python.**

# Keep FFmpegKit native bridge classes
-keep class com.arthenica.ffmpegkit.** { *; }
-dontwarn com.arthenica.ffmpegkit.**

# Keep BeatVault WebView JavaScript interface
-keepclassmembers class com.beatvault.android.MainActivity$BeatVaultJsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
