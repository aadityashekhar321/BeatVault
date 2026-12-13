package com.beatvault.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.webkit.ConsoleMessage
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.chaquo.python.Python
import org.json.JSONObject
import java.io.File

class MainActivity : AppCompatActivity() {

    companion object {
        private const val EXTRA_OPEN_UPDATE = "extra_open_update"
        private const val NOTIFICATION_ID_UPDATE = 4211
    }

    private lateinit var rootContainer: FrameLayout
    private lateinit var webView: WebView
    private lateinit var splashOverlay: LinearLayout
    private var serverPort: Int = 0
    private var pendingSharedText: String? = null
    private var pendingOpenUpdate: Boolean = false
    private var pendingInstallApkPath: String? = null
    private var lastBackPressTimeMs: Long = 0L

    private val permissionsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { /* Permissions requested gracefully */ }

    private val installPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) {
        val apkPath = pendingInstallApkPath ?: return@registerForActivityResult
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O || packageManager.canRequestPackageInstalls()) {
            pendingInstallApkPath = null
            launchApkInstaller(apkPath)
        } else {
            Toast.makeText(this, "Enable 'Install unknown apps' for BeatVault to auto-install.", Toast.LENGTH_LONG).show()
        }
    }

    private val folderPickerLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree()
    ) { treeUri: Uri? ->
        if (treeUri == null) {
            return@registerForActivityResult
        }
        try {
            val takeFlags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
            contentResolver.takePersistableUriPermission(treeUri, takeFlags)
        } catch (_: Exception) {
        }

        val displayPath = StorageHelper.saveChosenTreeUri(applicationContext, treeUri)
        val uriString = treeUri.toString()
        val payload = JSONObject().apply {
            put("custom_tree_uri", uriString)
            put("destination_display", displayPath)
            put("mode", "saf")
        }

        Thread {
            try {
                val py = Python.getInstance()
                val bridge = py.getModule("mobile_server_bridge")
                val apiObj = bridge.callAttr("get_api")
                apiObj?.callAttr("apply_android_folder_selection", uriString, displayPath)
            } catch (_: Exception) {
            }
            val quoted = JSONObject.quote(payload.toString())
            runOnUiThread {
                Toast.makeText(this, "Save location: $displayPath", Toast.LENGTH_SHORT).show()
                webView.evaluateJavascript(
                    "window.onAndroidFolderPicked && window.onAndroidFolderPicked(JSON.parse($quoted));",
                    null
                )
            }
        }.start()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        configureEdgeToEdgeSystemBars()
        buildRootViews()
        configureWebView()
        requestRuntimePermissions()

        PlaybackCommandBus.listener = { cmd ->
            runOnUiThread {
                val escaped = JSONObject.quote(cmd)
                webView.evaluateJavascript(
                    "window.__beatvaultMediaCommand && window.__beatvaultMediaCommand($escaped);",
                    null
                )
            }
        }

        pendingSharedText = extractSharedUrl(intent)
        pendingOpenUpdate = intent?.getBooleanExtra(EXTRA_OPEN_UPDATE, false) == true
        startEmbeddedBackend()
        registerBackNavigation()
    }

    private fun configureEdgeToEdgeSystemBars() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = Color.parseColor("#080A0F")
        window.navigationBarColor = Color.parseColor("#080A0F")
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
    }

    private fun buildRootViews() {
        val density = resources.displayMetrics.density
        rootContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#080A0F"))
        }

        webView = WebView(this)
        rootContainer.addView(
            webView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )

        splashOverlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#080A0F"))
            val pad = (24 * density).toInt()
            setPadding(pad, pad, pad, pad)

            val logo = ImageView(this@MainActivity).apply {
                setImageResource(R.mipmap.ic_launcher)
                val sz = (78 * density).toInt()
                layoutParams = LinearLayout.LayoutParams(sz, sz).apply {
                    bottomMargin = (14 * density).toInt()
                }
            }
            val title = TextView(this@MainActivity).apply {
                text = "BEATVAULT"
                setTextColor(Color.parseColor("#F1F5F9"))
                textSize = 20f
                typeface = Typeface.DEFAULT_BOLD
                gravity = Gravity.CENTER
            }
            val subtitle = TextView(this@MainActivity).apply {
                text = "Starting embedded audio engine..."
                setTextColor(Color.parseColor("#94A3B8"))
                textSize = 12f
                gravity = Gravity.CENTER
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply {
                    topMargin = (6 * density).toInt()
                    bottomMargin = (18 * density).toInt()
                }
            }
            val spinner = ProgressBar(this@MainActivity)
            addView(logo)
            addView(title)
            addView(subtitle)
            addView(spinner)
        }

        rootContainer.addView(
            splashOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )

        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, windowInsets ->
            val bars = windowInsets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }

        setContentView(rootContainer)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.getBooleanExtra(EXTRA_OPEN_UPDATE, false)) {
            webView.post {
                webView.evaluateJavascript("window.__beatvaultOpenUpdateModal && window.__beatvaultOpenUpdateModal();", null)
            }
        }
        val shared = extractSharedUrl(intent)
        if (!shared.isNullOrBlank()) {
            val escaped = JSONObject.quote(shared)
            webView.post {
                webView.evaluateJavascript("window.receiveAndroidSharedLink && window.receiveAndroidSharedLink($escaped);", null)
            }
        }
    }

    private fun extractSharedUrl(intent: Intent?): String? {
        if (intent?.action == Intent.ACTION_SEND && intent.type == "text/plain") {
            return intent.getStringExtra(Intent.EXTRA_TEXT)
        }
        return null
    }

    private fun requestRuntimePermissions() {
        val missing = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_MEDIA_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.READ_MEDIA_AUDIO)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.POST_NOTIFICATIONS)
            }
        } else {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.READ_EXTERNAL_STORAGE)
            }
            if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.Q &&
                ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED
            ) {
                missing.add(Manifest.permission.WRITE_EXTERNAL_STORAGE)
            }
        }
        if (missing.isNotEmpty()) {
            permissionsLauncher.launch(missing.toTypedArray())
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        webView.setBackgroundColor(Color.parseColor("#080A0F"))
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = true
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
        }
        webView.addJavascriptInterface(BeatVaultJsBridge(), "BeatVaultAndroid")
        webView.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(consoleMessage: ConsoleMessage?): Boolean = true
        }
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val url = request?.url?.toString() ?: return false
                if (url.startsWith("http://127.0.0.1:") || url.startsWith("http://localhost:")) {
                    return false
                }
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
                    true
                } catch (_: Exception) {
                    false
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                if (splashOverlay.visibility == View.VISIBLE) {
                    splashOverlay.animate()
                        .alpha(0f)
                        .setDuration(200)
                        .withEndAction { splashOverlay.visibility = View.GONE }
                        .start()
                }
                val shared = pendingSharedText
                if (!shared.isNullOrBlank()) {
                    pendingSharedText = null
                    val escaped = JSONObject.quote(shared)
                    view?.evaluateJavascript(
                        "window.receiveAndroidSharedLink && window.receiveAndroidSharedLink($escaped);",
                        null
                    )
                }
                if (pendingOpenUpdate) {
                    pendingOpenUpdate = false
                    view?.evaluateJavascript(
                        "window.__beatvaultOpenUpdateModal && window.__beatvaultOpenUpdateModal();",
                        null
                    )
                }
            }
        }
    }

    private fun startEmbeddedBackend() {
        Thread {
            try {
                val py = Python.getInstance()
                val hostBridge = AndroidHostBridge(applicationContext)
                py.getModule("ffmpeg_bridge").callAttr("register_android_host", hostBridge)

                val appFilesDir = filesDir.absolutePath
                val musicDir = StorageHelper.getDefaultMusicDir(applicationContext).absolutePath
                val serverMod = py.getModule("mobile_server_bridge")
                serverPort = serverMod.callAttr("start_server", appFilesDir, musicDir, "").toInt()

                val treeUri = StorageHelper.getSavedTreeUri(applicationContext)
                val display = StorageHelper.getSavedDisplayPath(applicationContext)
                val sub = StorageHelper.getSavedPublicSubfolder(applicationContext)
                val apiObj = serverMod.callAttr("get_api")
                if (treeUri.isNotBlank()) {
                    apiObj?.callAttr("apply_android_folder_selection", treeUri, display)
                } else {
                    apiObj?.callAttr("set_public_subfolder", sub)
                }

                runOnUiThread {
                    webView.loadUrl("http://127.0.0.1:$serverPort/index.html")
                }
            } catch (e: Exception) {
                runOnUiThread {
                    Toast.makeText(this, "BeatVault init error: ${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun registerBackNavigation() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript(
                    "(window.__beatvaultHandleBack ? window.__beatvaultHandleBack() : false)"
                ) { result ->
                    if (result != "true") {
                        val now = System.currentTimeMillis()
                        if (now - lastBackPressTimeMs < 2000L) {
                            finish()
                        } else {
                            lastBackPressTimeMs = now
                            Toast.makeText(
                                this@MainActivity,
                                "Press back again to exit BeatVault",
                                Toast.LENGTH_SHORT
                            ).show()
                        }
                    }
                }
            }
        })
    }

    private fun resolveSafeInternalApk(filePath: String): File? {
        return try {
            val target = File(filePath).canonicalFile
            if (!target.isFile || !target.name.lowercase().endsWith(".apk")) return null
            val filesRoot = filesDir.canonicalPath.trimEnd(File.separatorChar) + File.separatorChar
            val cacheRoot = cacheDir.canonicalPath.trimEnd(File.separatorChar) + File.separatorChar
            val tp = target.canonicalPath
            if (tp.startsWith(filesRoot) || tp.startsWith(cacheRoot)) target else null
        } catch (_: Exception) {
            null
        }
    }

    private fun launchApkInstaller(filePath: String): Boolean {
        val apkFile = resolveSafeInternalApk(filePath) ?: run {
            Toast.makeText(this, "Downloaded APK not found.", Toast.LENGTH_SHORT).show()
            return false
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !packageManager.canRequestPackageInstalls()) {
            pendingInstallApkPath = apkFile.absolutePath
            Toast.makeText(
                this,
                "Allow 'Install unknown apps' for BeatVault to auto-install updates.",
                Toast.LENGTH_LONG
            ).show()
            val permIntent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:$packageName")
            )
            installPermissionLauncher.launch(permIntent)
            return true
        }
        return try {
            val apkUri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", apkFile)
            val installIntent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(apkUri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(installIntent)
            true
        } catch (e: Exception) {
            Toast.makeText(this, "Unable to launch installer: ${e.message}", Toast.LENGTH_LONG).show()
            false
        }
    }

    override fun onDestroy() {
        PlaybackCommandBus.listener = null
        try {
            if (MediaPlaybackService.isRunning) {
                stopService(Intent(this, MediaPlaybackService::class.java))
            }
        } catch (_: Exception) {
        }
        webView.destroy()
        super.onDestroy()
    }

    inner class BeatVaultJsBridge {
        @JavascriptInterface
        fun shareTrack(filePath: String, title: String): Boolean {
            return StorageHelper.shareAudioFile(this@MainActivity, filePath, title)
        }

        @JavascriptInterface
        fun setPlaybackForegroundState(isPlaying: Boolean, title: String, artist: String, album: String) {
            try {
                if (title.isBlank()) {
                    if (MediaPlaybackService.isRunning) {
                        applicationContext.stopService(Intent(applicationContext, MediaPlaybackService::class.java))
                    }
                    return
                }
                if (!isPlaying && !MediaPlaybackService.isRunning) {
                    return
                }
                val intent = Intent(applicationContext, MediaPlaybackService::class.java).apply {
                    action = if (isPlaying) {
                        MediaPlaybackService.ACTION_START
                    } else {
                        MediaPlaybackService.ACTION_PAUSE
                    }
                    putExtra(MediaPlaybackService.EXTRA_PLAYING, isPlaying)
                    putExtra(MediaPlaybackService.EXTRA_TITLE, title.ifBlank { "BeatVault Audio" })
                    putExtra(MediaPlaybackService.EXTRA_ARTIST, artist.ifBlank { album.ifBlank { "BeatVault Vault" } })
                }
                ContextCompat.startForegroundService(applicationContext, intent)
            } catch (_: Exception) {
            }
        }

        @JavascriptInterface
        fun openExternalUrl(url: String): Boolean {
            if (!(url.startsWith("https://") || url.startsWith("http://"))) return false
            return try {
                val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                startActivity(intent)
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun notifyAppUpdateAvailable(version: String, releaseNotes: String) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
            ) {
                return
            }
            try {
                val tapIntent = Intent(this@MainActivity, MainActivity::class.java).apply {
                    flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                    putExtra(EXTRA_OPEN_UPDATE, true)
                }
                val pendingTap = PendingIntent.getActivity(
                    this@MainActivity,
                    31,
                    tapIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                val cleanVer = version.trim().removePrefix("android-").removePrefix("v")
                val bodyText = if (releaseNotes.isNotBlank()) {
                    "BeatVault Android v$cleanVer is ready — Tap to download & install."
                } else {
                    "New BeatVault Android v$cleanVer APK released. Tap to update."
                }
                val notif = NotificationCompat.Builder(this@MainActivity, BeatVaultApplication.CHANNEL_ID_UPDATES)
                    .setSmallIcon(R.mipmap.ic_launcher)
                    .setContentTitle("BeatVault v$cleanVer Available")
                    .setContentText(bodyText)
                    .setStyle(NotificationCompat.BigTextStyle().bigText(bodyText))
                    .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                    .setAutoCancel(true)
                    .setContentIntent(pendingTap)
                    .build()
                val nm = getSystemService(NotificationManager::class.java)
                nm?.notify(NOTIFICATION_ID_UPDATE, notif)
            } catch (_: Exception) {
            }
        }

        @JavascriptInterface
        fun installDownloadedApk(filePath: String): Boolean {
            if (filePath.isBlank()) return false
            return try {
                val canonical = resolveSafeInternalApk(filePath) ?: return false
                runOnUiThread {
                    launchApkInstaller(canonical.absolutePath)
                }
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun pickDestinationFolder() {
            runOnUiThread {
                try {
                    val saved = StorageHelper.getSavedTreeUri(applicationContext)
                    val initial: Uri? = if (saved.isNotBlank()) Uri.parse(saved) else null
                    folderPickerLauncher.launch(initial)
                } catch (e: Exception) {
                    Toast.makeText(this@MainActivity, "Folder picker unavailable: ${e.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }

        @JavascriptInterface
        fun setPublicMusicSubfolder(subfolder: String): String {
            val display = StorageHelper.savePublicSubfolder(applicationContext, subfolder)
            val cleanSub = StorageHelper.getSavedPublicSubfolder(applicationContext)
            Thread {
                try {
                    val py = Python.getInstance()
                    val apiObj = py.getModule("mobile_server_bridge").callAttr("get_api")
                    apiObj?.callAttr("set_public_subfolder", cleanSub)
                } catch (_: Exception) {
                }
            }.start()
            return JSONObject().apply {
                put("custom_tree_uri", "")
                put("public_subfolder", cleanSub)
                put("destination_display", display)
                put("mode", "mediastore")
            }.toString()
        }

        @JavascriptInterface
        fun resetDestinationFolder(): String {
            return setPublicMusicSubfolder("BeatVault")
        }

        @JavascriptInterface
        fun getStorageSummary(): String {
            return StorageHelper.getStorageConfigJson(applicationContext)
        }

        @JavascriptInterface
        fun showNativeToast(message: String) {
            runOnUiThread {
                Toast.makeText(this@MainActivity, message, Toast.LENGTH_SHORT).show()
            }
        }

        @JavascriptInterface
        fun getPublicMusicPathHint(): String {
            return StorageHelper.getSavedDisplayPath(applicationContext)
        }
    }
}
