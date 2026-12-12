package com.beatvault.android

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.ConsoleMessage
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.chaquo.python.Python
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var serverPort: Int = 0
    private var pendingSharedText: String? = null

    private val permissionsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { /* Permissions requested gracefully */ }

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

        webView = WebView(this)
        setContentView(webView)
        configureWebView()
        requestRuntimePermissions()

        pendingSharedText = extractSharedUrl(intent)
        startEmbeddedBackend()
        registerBackNavigation()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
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
                val shared = pendingSharedText
                if (!shared.isNullOrBlank()) {
                    pendingSharedText = null
                    val escaped = JSONObject.quote(shared)
                    view?.evaluateJavascript(
                        "window.receiveAndroidSharedLink && window.receiveAndroidSharedLink($escaped);",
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

                // Sync persisted SAF/MediaStore location into Python settings cleanly on startup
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
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                        isEnabled = true
                    }
                }
            }
        })
    }

    override fun onDestroy() {
        webView.destroy()
        super.onDestroy()
    }

    inner class BeatVaultJsBridge {
        @JavascriptInterface
        fun shareTrack(filePath: String, title: String): Boolean {
            return StorageHelper.shareAudioFile(this@MainActivity, filePath, title)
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
