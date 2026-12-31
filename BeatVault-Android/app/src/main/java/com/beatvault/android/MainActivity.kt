package com.beatvault.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.util.Base64
import android.util.Log
import android.view.Gravity
import android.view.View
import android.webkit.ConsoleMessage
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebViewAssetLoader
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
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.chaquo.python.Python
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.ByteArrayInputStream
import java.io.File
import java.io.FilterInputStream
import java.io.IOException
import java.io.InputStream
import java.io.RandomAccessFile
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class MainActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "BeatVaultMain"
        private const val EXTRA_OPEN_UPDATE = "extra_open_update"
        private const val NOTIFICATION_ID_UPDATE = 4211
        private const val APP_ORIGIN_HOST = "appassets.androidplatform.net"
        private const val APP_ORIGIN = "https://$APP_ORIGIN_HOST"
        private const val APP_ENTRY_URL = "$APP_ORIGIN/assets/mobile_gui/index.html"
    }

    private class BoundedRangeInputStream(
        file: File,
        startOffset: Long,
        private var remaining: Long
    ) : InputStream() {
        private val raf = RandomAccessFile(file, "r").apply {
            if (startOffset > 0L) seek(startOffset)
        }

        override fun read(): Int {
            if (remaining <= 0L) return -1
            val b = raf.read()
            if (b >= 0) {
                remaining--
            } else {
                throw IOException("Unexpected EOF while reading audio stream")
            }
            return b
        }

        override fun read(b: ByteArray, off: Int, len: Int): Int {
            if (remaining <= 0L) return -1
            val toRead = len.toLong().coerceAtMost(remaining).toInt()
            if (toRead <= 0) return -1
            val n = raf.read(b, off, toRead)
            if (n > 0) {
                remaining -= n
            } else if (n < 0) {
                throw IOException("Unexpected EOF while reading audio stream")
            }
            return n
        }

        override fun skip(n: Long): Long {
            if (n <= 0L || remaining <= 0L) return 0L
            val toSkip = n.coerceAtMost(remaining)
            raf.seek(raf.filePointer + toSkip)
            remaining -= toSkip
            return toSkip
        }

        override fun available(): Int {
            return remaining.coerceAtMost(Int.MAX_VALUE.toLong()).toInt()
        }

        override fun close() {
            try {
                raf.close()
            } catch (_: Exception) {
            }
        }
    }

    private lateinit var rootContainer: FrameLayout
    private lateinit var webView: WebView
    private lateinit var splashOverlay: LinearLayout
    private lateinit var assetLoader: WebViewAssetLoader
    private val apiExecutor: ExecutorService = Executors.newFixedThreadPool(4) { runnable ->
        Thread(runnable, "BeatVaultApiWorker").apply { isDaemon = true }
    }
    private val bgExecutor: ExecutorService = Executors.newFixedThreadPool(3) { runnable ->
        Thread(runnable, "BeatVaultBgWorker").apply { isDaemon = true }
    }

    private fun runApiTask(isSlowBg: Boolean = false, task: () -> Unit) {
        if (isFinishing || isDestroyed) return
        val pool = if (isSlowBg) bgExecutor else apiExecutor
        if (pool.isShutdown) return
        try {
            pool.execute {
                if (!isFinishing && !isDestroyed) {
                    task()
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun evaluateSafeJs(script: String) {
        if (isFinishing || isDestroyed) return
        webView.post {
            if (!isFinishing && !isDestroyed) {
                try {
                    webView.evaluateJavascript(script, null)
                } catch (_: Exception) {
                }
            }
        }
    }
    @Volatile
    private var trustedAppOriginLoaded: Boolean = false
    private var cachedFallbackCoverBytes: ByteArray? = null
    private var pendingSharedText: String? = null
    private var pendingOpenUpdate: Boolean = false
    private var isPageLoaded: Boolean = false
    private var lastBackPressTimeMs: Long = 0L

    private val permissionsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { /* Permissions requested gracefully */ }

    private val folderPickerLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree()
    ) { treeUri: Uri? ->
        if (treeUri == null) {
            return@registerForActivityResult
        }
        var persistError: String? = null
        try {
            val takeFlags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
            contentResolver.takePersistableUriPermission(treeUri, takeFlags)
        } catch (e: Exception) {
            Log.w(TAG, "takePersistableUriPermission failed for $treeUri: ${e.message}")
            persistError = e.message ?: "Permission could not be persisted"
        }

        val uriString = treeUri.toString()
        if (persistError != null || !StorageHelper.hasPersistedTreePermission(applicationContext, uriString)) {
            val errMsg = persistError ?: "Folder write permission was not persisted"
            Log.w(TAG, "Folder selection aborted; permission not persisted for $uriString: $errMsg")
            val errPayload = JSONObject().apply {
                put("success", false)
                put("error", errMsg)
            }
            val quotedErr = JSONObject.quote(errPayload.toString())
            Toast.makeText(this, "Could not grant persistent folder access: $errMsg", Toast.LENGTH_LONG).show()
            webView.evaluateJavascript(
                "window.onAndroidFolderPicked && window.onAndroidFolderPicked(JSON.parse($quotedErr));",
                null
            )
            return@registerForActivityResult
        }

        val displayPath = StorageHelper.saveChosenTreeUri(applicationContext, treeUri)
        val payload = JSONObject().apply {
            put("success", true)
            put("custom_tree_uri", uriString)
            put("destination_display", displayPath)
            put("mode", "saf")
        }

        runApiTask {
            try {
                val py = Python.getInstance()
                val bridge = py.getModule("mobile_server_bridge")
                val apiObj = bridge.callAttr("get_api")
                apiObj?.callAttr("apply_android_folder_selection", uriString, displayPath)
            } catch (e: Exception) {
                Log.w(TAG, "Failed to sync chosen folder to Python API: ${e.message}")
            }
            val quoted = JSONObject.quote(payload.toString())
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                Toast.makeText(this, "Save location: $displayPath", Toast.LENGTH_SHORT).show()
                webView.evaluateJavascript(
                    "window.onAndroidFolderPicked && window.onAndroidFolderPicked(JSON.parse($quoted));",
                    null
                )
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        configureEdgeToEdgeSystemBars()
        buildRootViews()
        configureWebView()
        requestRuntimePermissions()

        PlaybackCommandBus.listener = { cmd ->
            val escaped = JSONObject.quote(cmd)
            evaluateSafeJs("window.__beatvaultMediaCommand && window.__beatvaultMediaCommand($escaped);")
        }

        pendingSharedText = extractSharedUrl(intent)
        pendingOpenUpdate = intent?.getBooleanExtra(EXTRA_OPEN_UPDATE, false) == true
        startEmbeddedBackend()
        registerBackNavigation()
    }

    private fun configureEdgeToEdgeSystemBars() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = Color.parseColor("#000000")
        window.navigationBarColor = Color.parseColor("#000000")
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
    }

    private fun buildRootViews() {
        val density = resources.displayMetrics.density
        rootContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#000000"))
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
            setBackgroundColor(Color.parseColor("#000000"))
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
            if (isPageLoaded) {
                webView.post {
                    webView.evaluateJavascript("window.__beatvaultOpenUpdateModal && window.__beatvaultOpenUpdateModal();", null)
                }
            } else {
                pendingOpenUpdate = true
            }
        }
        val shared = extractSharedUrl(intent)
        if (!shared.isNullOrBlank()) {
            if (isPageLoaded) {
                val escaped = JSONObject.quote(shared)
                webView.post {
                    webView.evaluateJavascript("window.receiveAndroidSharedLink && window.receiveAndroidSharedLink($escaped);", null)
                }
            } else {
                pendingSharedText = shared
            }
        }
    }

    private fun extractSharedUrl(intent: Intent?): String? {
        if (intent?.action == Intent.ACTION_SEND) {
            val t = intent.type?.lowercase() ?: ""
            if (t.startsWith("text/")) {
                return intent.getStringExtra(Intent.EXTRA_TEXT)
            }
        }
        return null
    }

    private fun requestRuntimePermissions() {
        val missing = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.POST_NOTIFICATIONS)
            }
        } else if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.P) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.READ_EXTERNAL_STORAGE)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.WRITE_EXTERNAL_STORAGE)
            }
        }
        if (missing.isNotEmpty()) {
            permissionsLauncher.launch(missing.toTypedArray())
        }
    }

    private fun isAllowedExternalUri(uri: Uri): Boolean {
        if (!uri.scheme.equals("https", ignoreCase = true)) return false
        val host = uri.host?.lowercase() ?: return false
        return host == "github.com" ||
            host == "objects.githubusercontent.com" ||
            host == "release-assets.githubusercontent.com" ||
            host == "beatvault-app.pages.dev"
    }

    private fun detectAudioMime(fileName: String): String {
        val lower = fileName.lowercase()
        return when {
            lower.endsWith(".flac") -> "audio/flac"
            lower.endsWith(".m4a") -> "audio/mp4"
            lower.endsWith(".opus") -> "audio/opus"
            lower.endsWith(".ogg") -> "audio/ogg"
            lower.endsWith(".wav") -> "audio/wav"
            else -> "audio/mpeg"
        }
    }

    private fun getFallbackCoverBytes(): ByteArray {
        cachedFallbackCoverBytes?.let { return it }
        val loaded = try {
            assets.open("mobile_gui/assets/icon_transparent.png").use { it.readBytes() }
        } catch (_: Exception) {
            ByteArray(0)
        }
        cachedFallbackCoverBytes = loaded
        return loaded
    }

    private fun serveCoverResponse(rawPath: String, remoteUrl: String = "", title: String = "", artist: String = ""): WebResourceResponse {
        val corsHeaders = mapOf(
            "Cache-Control" to "max-age=3600",
            "Access-Control-Allow-Origin" to APP_ORIGIN
        )
        try {
            val rawJson = Python.getInstance()
                .getModule("mobile_server_bridge")
                .callAttr("get_cover_payload_json", rawPath, remoteUrl, title, artist)
                ?.toString()
            if (!rawJson.isNullOrBlank()) {
                val obj = JSONObject(rawJson)
                if (obj.optBoolean("found", false)) {
                    val mime = obj.optString("mime", "image/jpeg").ifBlank { "image/jpeg" }
                    val imgBytes = Base64.decode(obj.optString("b64", ""), Base64.DEFAULT)
                    if (imgBytes.isNotEmpty()) {
                        return WebResourceResponse(
                            mime,
                            null,
                            200,
                            "OK",
                            corsHeaders,
                            ByteArrayInputStream(imgBytes)
                        )
                    }
                }
            }
        } catch (_: Exception) {
        }
        return WebResourceResponse(
            "application/json",
            "UTF-8",
            404,
            "Not Found",
            mapOf(
                "Cache-Control" to "no-store",
                "Access-Control-Allow-Origin" to APP_ORIGIN
            ),
            ByteArrayInputStream("""{"found":false}""".toByteArray())
        )
    }

    private fun serveAudioStreamResponse(rawPath: String, request: WebResourceRequest): WebResourceResponse {
        val noStoreError = mapOf(
            "Cache-Control" to "no-store",
            "Access-Control-Allow-Origin" to APP_ORIGIN
        )
        val resolvedPath = try {
            Python.getInstance()
                .getModule("mobile_server_bridge")
                .callAttr("resolve_stream_path", rawPath)
                ?.toString() ?: ""
        } catch (_: Exception) {
            ""
        }
        val file = if (resolvedPath.isNotBlank()) File(resolvedPath) else null
        if (file == null || !file.isFile || file.length() <= 0L) {
            return WebResourceResponse(
                "application/json",
                "UTF-8",
                404,
                "Not Found",
                noStoreError,
                ByteArrayInputStream("""{"success":false,"error":"Audio file not found"}""".toByteArray())
            )
        }

        val fileSize = file.length()
        val mime = detectAudioMime(file.name)
        val rangeHeader = request.requestHeaders?.entries
            ?.firstOrNull { it.key.equals("Range", ignoreCase = true) }
            ?.value

        var start = 0L
        var end = fileSize - 1L
        var statusCode = 200
        var reasonPhrase = "OK"

        if (!rangeHeader.isNullOrBlank()) {
            val match = Regex("""^bytes=(\d*)-(\d*)$""").find(rangeHeader.trim())
            if (match != null) {
                val sStr = match.groupValues[1]
                val eStr = match.groupValues[2]
                var invalid = false
                if (sStr.isEmpty() && eStr.isEmpty()) {
                    invalid = true
                } else if (sStr.isNotEmpty()) {
                    start = sStr.toLongOrNull() ?: -1L
                    end = if (eStr.isNotEmpty()) (eStr.toLongOrNull() ?: -1L) else (fileSize - 1L)
                } else {
                    val suffix = eStr.toLongOrNull() ?: 0L
                    if (suffix <= 0L) {
                        invalid = true
                    } else {
                        start = (fileSize - suffix).coerceAtLeast(0L)
                        end = fileSize - 1L
                    }
                }
                if (invalid || start < 0L || start >= fileSize || start > end) {
                    return WebResourceResponse(
                        mime,
                        null,
                        416,
                        "Range Not Satisfiable",
                        mapOf(
                            "Content-Range" to "bytes */$fileSize",
                            "Content-Length" to "0",
                            "Accept-Ranges" to "bytes",
                            "Access-Control-Allow-Origin" to APP_ORIGIN
                        ),
                        ByteArrayInputStream(ByteArray(0))
                    )
                }
                end = end.coerceAtMost(fileSize - 1L)
                statusCode = 206
                reasonPhrase = "Partial Content"
            }
        }

        val contentLen = (end - start) + 1L
        val headers = HashMap<String, String>().apply {
            put("Accept-Ranges", "bytes")
            put("Content-Length", contentLen.toString())
            put("Cache-Control", "private, max-age=120")
            put("ETag", "\"$fileSize-${file.lastModified()}\"")
            put("Access-Control-Allow-Origin", APP_ORIGIN)
            if (statusCode == 206) {
                put("Content-Range", "bytes $start-$end/$fileSize")
            }
        }

        val stream: InputStream = if (request.method.equals("HEAD", ignoreCase = true)) {
            ByteArrayInputStream(ByteArray(0))
        } else {
            BoundedRangeInputStream(file, start, contentLen)
        }
        return WebResourceResponse(mime, null, statusCode, reasonPhrase, headers, stream)
    }

    private fun fetchOnlineStreamTarget(streamKey: String, forceRefresh: Boolean): JSONObject {
        return try {
            val raw = Python.getInstance()
                .getModule("mobile_server_bridge")
                .callAttr("get_online_stream_target_json", streamKey, forceRefresh)
                ?.toString() ?: """{"found":false}"""
            JSONObject(raw)
        } catch (_: Exception) {
            JSONObject("""{"found":false}""")
        }
    }

    private fun promoteOnlineStreamTarget(streamKey: String, workingUrl: String, failedUrl: String = "") {
        try {
            if (workingUrl.isBlank()) return
            Python.getInstance()
                .getModule("mobile_server_bridge")
                .callAttr("promote_online_stream_target", streamKey, workingUrl, failedUrl)
        } catch (_: Exception) {
            // Best-effort cache optimization
        }
    }

    private fun isPublicHttpsUrl(urlStr: String): Boolean {
        return try {
            val parsed = URL(urlStr)
            if (!parsed.protocol.equals("https", ignoreCase = true)) return false
            val host = (parsed.host ?: "").trim().lowercase(java.util.Locale.ROOT)
            if (host.isBlank() || host == "localhost" || host.endsWith(".local")) return false
            val addrs = java.net.InetAddress.getAllByName(host)
            if (addrs.isEmpty()) return false
            !addrs.any { addr ->
                addr.isAnyLocalAddress || addr.isLoopbackAddress || addr.isSiteLocalAddress || addr.isLinkLocalAddress || addr.isMulticastAddress
            }
        } catch (_: Exception) {
            false
        }
    }

    private fun openHttpsUpstreamConnection(
        startUrl: String,
        targetHeaders: JSONObject?,
        rangeHeader: String?,
        connectTimeoutMs: Int = 5000
    ): HttpURLConnection? {
        var currentUrl = startUrl.trim()
        val initialHost = try {
            URL(currentUrl).host.lowercase(java.util.Locale.ROOT)
        } catch (_: Exception) {
            ""
        }
        for (hop in 0 until 5) {
            if (!isPublicHttpsUrl(currentUrl)) {
                return null
            }
            val currentHost = URL(currentUrl).host.lowercase(java.util.Locale.ROOT)
            val sameHostOrGoogleVideo = (currentHost == initialHost) || (
                initialHost.endsWith(".googlevideo.com") && currentHost.endsWith(".googlevideo.com")
            )
            val conn = (URL(currentUrl).openConnection() as? HttpURLConnection) ?: return null
            conn.instanceFollowRedirects = false
            conn.requestMethod = "GET"
            conn.connectTimeout = connectTimeoutMs.coerceIn(3000, 12000)
            conn.readTimeout = 18000
            conn.useCaches = false
            if (targetHeaders != null && sameHostOrGoogleVideo) {
                val keys = targetHeaders.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    val value = targetHeaders.optString(key, "")
                    if (key.isNullOrBlank() || value.isBlank()) continue
                    val lower = key.lowercase(java.util.Locale.ROOT)
                    if (lower == "range" || lower == "host" || lower == "connection" || lower == "accept-encoding" || lower == "content-length") {
                        continue
                    }
                    conn.setRequestProperty(key, value)
                }
            }
            conn.setRequestProperty("Accept-Encoding", "identity")
            if (!rangeHeader.isNullOrBlank()) {
                conn.setRequestProperty("Range", rangeHeader)
            }
            val code = conn.responseCode
            if (code == HttpURLConnection.HTTP_MOVED_PERM ||
                code == HttpURLConnection.HTTP_MOVED_TEMP ||
                code == 303 ||
                code == 307 ||
                code == 308
            ) {
                val location = conn.getHeaderField("Location")
                conn.disconnect()
                if (location.isNullOrBlank()) {
                    return null
                }
                currentUrl = URL(URL(currentUrl), location).toString()
                continue
            }
            return conn
        }
        return null
    }

    private fun openOnlineStreamWithFailover(
        streamKey: String,
        target: JSONObject,
        rangeHeader: String?
    ): Pair<HttpURLConnection?, JSONObject> {
        fun tryTargetCandidates(curTarget: JSONObject): HttpURLConnection? {
            val primaryUrl = curTarget.optString("url", "").trim()
            if (primaryUrl.isBlank()) return null
            val candidates = ArrayList<String>()
            candidates.add(primaryUrl)
            val arr = curTarget.optJSONArray("fallback_urls")
            if (arr != null) {
                for (i in 0 until arr.length()) {
                    val u = arr.optString(i, "").trim()
                    if (u.isNotBlank() && !candidates.contains(u)) candidates.add(u)
                }
            }
            val targetHdrs = curTarget.optJSONObject("headers")
            for (idx in candidates.indices) {
                val candUrl = candidates[idx]
                val timeoutMs = if (idx == 0 && candidates.size > 1) 4500 else 7500
                var attemptConn: HttpURLConnection? = null
                try {
                    val activeConn = openHttpsUpstreamConnection(candUrl, targetHdrs, rangeHeader, timeoutMs)
                        ?: continue
                    attemptConn = activeConn
                    val code = activeConn.responseCode
                    if (code == 416) {
                        return activeConn
                    }
                    if (code in 200..399) {
                        val finalUrl = runCatching { activeConn.url?.toString() ?: candUrl }.getOrDefault(candUrl)
                        if (idx > 0 || finalUrl != primaryUrl) {
                            promoteOnlineStreamTarget(streamKey, finalUrl, if (idx > 0) primaryUrl else "")
                        }
                        return activeConn
                    }
                    try { activeConn.errorStream?.close() } catch (_: Exception) {}
                    activeConn.disconnect()
                    attemptConn = null
                } catch (_: Exception) {
                    try { attemptConn?.disconnect() } catch (_: Exception) {}
                    attemptConn = null
                }
            }
            return null
        }

        val initialConn = tryTargetCandidates(target)
        if (initialConn != null) {
            return Pair(initialConn, target)
        }
        val refreshed = fetchOnlineStreamTarget(streamKey, true)
        if (refreshed.optBoolean("found", false) && refreshed.optString("url", "").isNotBlank()) {
            val retryConn = tryTargetCandidates(refreshed)
            return Pair(retryConn, refreshed)
        }
        return Pair(null, target)
    }

    private fun serveOnlineStreamResponse(streamKey: String, request: WebResourceRequest): WebResourceResponse {
        val noStoreError = mapOf(
            "Cache-Control" to "no-store",
            "Accept-Ranges" to "bytes",
            "Access-Control-Allow-Origin" to APP_ORIGIN,
            "Access-Control-Expose-Headers" to "Content-Length, Content-Range, Accept-Ranges"
        )
        val cleanKey = streamKey.trim()
        if (cleanKey.isBlank()) {
            return WebResourceResponse(
                "application/json",
                "UTF-8",
                400,
                "Bad Request",
                noStoreError,
                ByteArrayInputStream("""{"success":false,"error":"Missing stream key"}""".toByteArray())
            )
        }

        var target = fetchOnlineStreamTarget(cleanKey, false)
        if (!target.optBoolean("found", false) || target.optString("url", "").isBlank()) {
            return WebResourceResponse(
                "application/json",
                "UTF-8",
                404,
                "Not Found",
                noStoreError,
                ByteArrayInputStream("""{"success":false,"error":"Online stream target not found"}""".toByteArray())
            )
        }

        val rangeHeader = request.requestHeaders?.entries
            ?.firstOrNull { it.key.equals("Range", ignoreCase = true) }
            ?.value
            ?.trim()

        var conn: HttpURLConnection? = null
        try {
            val pair = openOnlineStreamWithFailover(cleanKey, target, rangeHeader)
            conn = pair.first
            target = pair.second
            val statusCode = conn?.responseCode ?: 502

            val readyConn = conn
            if (readyConn == null || statusCode >= 400) {
                val failCode = if (statusCode == 416) 416 else 502
                val errHeaders = HashMap<String, String>(noStoreError)
                if (failCode == 416) {
                    val cr = readyConn?.getHeaderField("Content-Range")
                    if (!cr.isNullOrBlank()) errHeaders["Content-Range"] = cr
                }
                errHeaders["Content-Length"] = "0"
                readyConn?.disconnect()
                conn = null
                return WebResourceResponse(
                    "application/json",
                    "UTF-8",
                    failCode,
                    if (failCode == 416) "Range Not Satisfiable" else "Bad Gateway",
                    errHeaders,
                    ByteArrayInputStream(ByteArray(0))
                )
            }

            val rawMime = readyConn.contentType ?: target.optString("mime", "audio/mp4")
            val cleanMime = rawMime.substringBefore(";").trim().ifBlank { "audio/mp4" }
            val reason = readyConn.responseMessage?.takeIf { it.isNotBlank() }
                ?: if (statusCode == 206) "Partial Content" else "OK"

            val respHeaders = HashMap<String, String>()
            val cl = readyConn.getHeaderField("Content-Length")
            if (!cl.isNullOrBlank()) respHeaders["Content-Length"] = cl
            val cr = readyConn.getHeaderField("Content-Range")
            if (!cr.isNullOrBlank()) respHeaders["Content-Range"] = cr
            respHeaders["Accept-Ranges"] = readyConn.getHeaderField("Accept-Ranges")?.takeIf { it.isNotBlank() } ?: "bytes"
            respHeaders["Cache-Control"] = "no-store"
            respHeaders["Access-Control-Allow-Origin"] = APP_ORIGIN
            respHeaders["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges"

            if (request.method.equals("HEAD", ignoreCase = true)) {
                readyConn.disconnect()
                conn = null
                return WebResourceResponse(cleanMime, null, statusCode, reason, respHeaders, ByteArrayInputStream(ByteArray(0)))
            }

            val expectedLength = if (statusCode == 200 || statusCode == 206) {
                cl?.toLongOrNull() ?: -1L
            } else {
                -1L
            }
            val contentEncoding = readyConn.contentEncoding?.trim()?.lowercase() ?: ""
            val checkExactLength = expectedLength > 0L && (contentEncoding.isEmpty() || contentEncoding == "identity")
            val buffered = BufferedInputStream(readyConn.inputStream, 32768)
            val stream = object : FilterInputStream(buffered) {
                @Volatile
                private var closed = false
                private var bytesRead = 0L

                private fun verifyCompleteOnEof() {
                    if (checkExactLength && bytesRead < expectedLength) {
                        throw IOException("Premature online stream EOF ($bytesRead/$expectedLength)")
                    }
                }

                override fun read(): Int {
                    val b = super.read()
                    if (b >= 0) {
                        bytesRead++
                    } else {
                        verifyCompleteOnEof()
                    }
                    return b
                }

                override fun read(b: ByteArray, off: Int, len: Int): Int {
                    val n = super.read(b, off, len)
                    if (n > 0) {
                        bytesRead += n.toLong()
                    } else if (n < 0) {
                        verifyCompleteOnEof()
                    }
                    return n
                }

                override fun skip(n: Long): Long {
                    val skipped = super.skip(n)
                    if (skipped > 0L) {
                        bytesRead += skipped
                    }
                    return skipped
                }

                override fun close() {
                    if (closed) return
                    closed = true
                    try {
                        super.close()
                    } finally {
                        readyConn.disconnect()
                    }
                }
            }
            conn = null
            return WebResourceResponse(cleanMime, null, statusCode, reason, respHeaders, stream)
        } catch (_: Exception) {
            try { conn?.disconnect() } catch (_: Exception) {}
            return WebResourceResponse(
                "application/json",
                "UTF-8",
                502,
                "Bad Gateway",
                noStoreError,
                ByteArrayInputStream("""{"success":false,"error":"Upstream stream connection error"}""".toByteArray())
            )
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        assetLoader = WebViewAssetLoader.Builder()
            .setDomain(APP_ORIGIN_HOST)
            .setHttpAllowed(false)
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        webView.setBackgroundColor(Color.parseColor("#000000"))
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
            allowContentAccess = false
            javaScriptCanOpenWindowsAutomatically = false
            setSupportMultipleWindows(false)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                safeBrowsingEnabled = true
            }
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
        }
        webView.addJavascriptInterface(BeatVaultJsBridge(), "BeatVaultAndroid")
        webView.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(consoleMessage: ConsoleMessage?): Boolean = true
        }
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                if (uri.scheme.equals("https", ignoreCase = true) &&
                    uri.host.equals(APP_ORIGIN_HOST, ignoreCase = true) &&
                    uri.path?.startsWith("/assets/mobile_gui/") == true
                ) {
                    return false
                }
                if (!isAllowedExternalUri(uri)) {
                    return true
                }
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    true
                } catch (_: Exception) {
                    true
                }
            }

            override fun shouldInterceptRequest(view: WebView?, request: WebResourceRequest?): WebResourceResponse? {
                val uri = request?.url ?: return null
                if (!uri.scheme.equals("https", ignoreCase = true) ||
                    !uri.host.equals(APP_ORIGIN_HOST, ignoreCase = true)
                ) {
                    return null
                }
                val reqPath = uri.path ?: ""
                if (reqPath == "/api/cover") {
                    return serveCoverResponse(
                        uri.getQueryParameter("path") ?: "",
                        uri.getQueryParameter("remote") ?: "",
                        uri.getQueryParameter("title") ?: "",
                        uri.getQueryParameter("artist") ?: ""
                    )
                }
                if (reqPath == "/api/stream") {
                    return serveAudioStreamResponse(uri.getQueryParameter("path") ?: "", request)
                }
                if (reqPath == "/api/online_stream") {
                    return serveOnlineStreamResponse(uri.getQueryParameter("key") ?: "", request)
                }
                if (reqPath.startsWith("/api/")) {
                    return WebResourceResponse(
                        "application/json",
                        "UTF-8",
                        404,
                        "Not Found",
                        mapOf("Cache-Control" to "no-store"),
                        ByteArrayInputStream("""{"success":false,"error":"Unknown API route"}""".toByteArray())
                    )
                }
                if (reqPath == "/" || reqPath == "/index.html") {
                    return assetLoader.shouldInterceptRequest(Uri.parse(APP_ENTRY_URL))
                }
                return assetLoader.shouldInterceptRequest(uri)
            }

            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                super.onPageStarted(view, url, favicon)
                trustedAppOriginLoaded = (url ?: "").startsWith("$APP_ORIGIN/assets/mobile_gui/")
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                trustedAppOriginLoaded = (url ?: "").startsWith("$APP_ORIGIN/assets/mobile_gui/")
                isPageLoaded = true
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
                        "window.__beatvaultPendingOpenUpdate = true; window.__beatvaultCheckUpdatesBg = function(){}; window.__beatvaultOpenUpdateModal && window.__beatvaultOpenUpdateModal();",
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
                serverMod.callAttr("init_backend", appFilesDir, musicDir, "")

                val mode = StorageHelper.getSavedStorageMode(applicationContext)
                val treeUri = if (mode == "saf") StorageHelper.getSavedTreeUri(applicationContext) else ""
                val display = StorageHelper.getSavedDisplayPath(applicationContext)
                val sub = StorageHelper.getSavedPublicSubfolder(applicationContext)
                val apiObj = serverMod.callAttr("get_api")
                apiObj?.callAttr("sync_android_storage_config", treeUri, display, sub, mode)

                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        webView.loadUrl(APP_ENTRY_URL)
                    }
                }
            } catch (e: Exception) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        Toast.makeText(this, "BeatVault init error: ${e.message}", Toast.LENGTH_LONG).show()
                    }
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

    override fun onDestroy() {
        trustedAppOriginLoaded = false
        PlaybackCommandBus.listener = null
        try {
            apiExecutor.shutdownNow()
            bgExecutor.shutdownNow()
        } catch (_: Exception) {
        }
        try {
            if (MediaPlaybackService.isRunning) {
                stopService(Intent(this, MediaPlaybackService::class.java))
            }
        } catch (_: Exception) {
        }
        try {
            rootContainer.removeView(webView)
            webView.stopLoading()
            webView.destroy()
        } catch (_: Exception) {
        }
        super.onDestroy()
    }

    private fun deliverApiResult(reqId: String, ok: Boolean, payload: String) {
        if (isFinishing || isDestroyed) return
        val qId = JSONObject.quote(reqId)
        val qPayload = JSONObject.quote(payload)
        webView.post {
            if (!isFinishing && !isDestroyed) {
                webView.evaluateJavascript(
                    "window.__bvResolveApi && window.__bvResolveApi($qId, $ok, $qPayload);",
                    null
                )
            }
        }
    }

    inner class BeatVaultJsBridge {
        @JavascriptInterface
        fun callApiAsync(reqId: String, method: String, path: String, bodyJson: String) {
            if (!trustedAppOriginLoaded) {
                deliverApiResult(reqId, false, "Untrusted WebView origin")
                return
            }
            val cleanRoute = path.substringBefore('?')
            val isSlowBg = cleanRoute == "/api/discover_music" ||
                cleanRoute == "/api/get_recommendations" ||
                cleanRoute == "/api/get_daily_mixes" ||
                cleanRoute == "/api/get_fresh_radar" ||
                cleanRoute == "/api/get_mood_mix" ||
                cleanRoute == "/api/get_artist_hub" ||
                cleanRoute == "/api/get_home_playlists" ||
                cleanRoute == "/api/search_lyrics" ||
                cleanRoute == "/api/get_time_of_day_mix" ||
                cleanRoute == "/api/get_song_radio" ||
                cleanRoute == "/api/generate_smart_playlist" ||
                cleanRoute == "/api/suggest_playlist_additions" ||
                cleanRoute == "/api/load_playlist" ||
                cleanRoute == "/api/check_for_updates" ||
                cleanRoute == "/api/get_online_stream_url"
            runApiTask(isSlowBg = isSlowBg) {
                try {
                    val py = Python.getInstance()
                    val bridge = py.getModule("mobile_server_bridge")
                    val respJson = bridge.callAttr("dispatch_api_json", method, path, bodyJson)?.toString()
                        ?: """{"success":false,"error":"Empty backend response"}"""
                    deliverApiResult(reqId, true, respJson)
                } catch (e: Exception) {
                    deliverApiResult(reqId, false, e.message ?: "Native bridge failure")
                }
            }
        }

        @JavascriptInterface
        fun shareTrack(filePath: String, title: String): Boolean {
            if (!trustedAppOriginLoaded) return false
            return StorageHelper.shareAudioFile(this@MainActivity, filePath, title)
        }

        @JavascriptInterface
        fun shareImageDataUrl(dataUrl: String, title: String): Boolean {
            if (!trustedAppOriginLoaded) return false
            return StorageHelper.shareImageDataUrl(this@MainActivity, dataUrl, title)
        }

        @JavascriptInterface
        fun saveImageDataUrl(dataUrl: String, title: String): Boolean {
            if (!trustedAppOriginLoaded) return false
            return StorageHelper.saveImageDataUrlToDownloads(this@MainActivity, dataUrl, title)
        }

        @JavascriptInterface
        fun syncSystemBarTheme(themeMode: String, amoled: Boolean) {
            if (!trustedAppOriginLoaded) return
            val mode = themeMode.trim().lowercase()
            val bgHex = when {
                mode == "light" -> "#F7F8FC"
                else -> "#000000"
            }
            val lightBars = (mode == "light")
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                try {
                    val colorInt = Color.parseColor(bgHex)
                    window.statusBarColor = colorInt
                    window.navigationBarColor = colorInt
                    window.decorView.setBackgroundColor(colorInt)
                    rootContainer.setBackgroundColor(colorInt)
                    webView.setBackgroundColor(colorInt)
                    WindowInsetsControllerCompat(window, window.decorView).apply {
                        isAppearanceLightStatusBars = lightBars
                        isAppearanceLightNavigationBars = lightBars
                    }
                } catch (_: Exception) {
                }
            }
        }

        @JavascriptInterface
        fun setPlaybackForegroundState(isPlaying: Boolean, title: String, artist: String, album: String) {
            if (!trustedAppOriginLoaded) return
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
                if (isPlaying) {
                    ContextCompat.startForegroundService(applicationContext, intent)
                } else if (MediaPlaybackService.isRunning) {
                    applicationContext.startService(intent)
                }
            } catch (_: Exception) {
            }
        }

        @JavascriptInterface
        fun openExternalUrl(url: String): Boolean {
            if (!trustedAppOriginLoaded) return false
            return try {
                val uri = Uri.parse(url.trim())
                if (!isAllowedExternalUri(uri)) return false
                val intent = Intent(Intent.ACTION_VIEW, uri).apply {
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
            if (!trustedAppOriginLoaded) return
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
                val highlightLines = releaseNotes
                    .replace(Regex("<!--([\\s\\S]*?)-->"), "\n")
                    .lineSequence()
                    .map { raw ->
                        raw.trim()
                            .removePrefix("- ")
                            .removePrefix("* ")
                            .removePrefix("• ")
                            .replace(Regex("^#{1,6}\\s+"), "")
                            .replace("**", "")
                            .replace("`", "")
                            .trim()
                    }
                    .filter { line ->
                        line.isNotBlank() &&
                            !line.startsWith("http://", ignoreCase = true) &&
                            !line.startsWith("https://", ignoreCase = true) &&
                            !line.startsWith("Full Changelog:", ignoreCase = true) &&
                            !line.startsWith("Latest CI Build:", ignoreCase = true) &&
                            !line.startsWith("SHA-256:", ignoreCase = true) &&
                            !line.startsWith("What's New", ignoreCase = true) &&
                            !line.startsWith("Latest Build Changes", ignoreCase = true)
                    }
                    .distinct()
                    .take(5)
                    .toList()

                val shortText = if (highlightLines.isNotEmpty()) {
                    val first = highlightLines.first()
                    if (highlightLines.size > 1) {
                        "What's New: $first (+${highlightLines.size - 1} more)"
                    } else {
                        "What's New: $first"
                    }
                } else {
                    "New BeatVault Android v$cleanVer APK released. Tap to view & download."
                }
                val expandedText = if (highlightLines.isNotEmpty()) {
                    val bullets = highlightLines.joinToString("\n") { "• $it" }
                    "What's New in v$cleanVer:\n$bullets\n\nTap to view & download APK."
                } else {
                    shortText
                }
                val notif = NotificationCompat.Builder(this@MainActivity, BeatVaultApplication.CHANNEL_ID_UPDATES)
                    .setSmallIcon(R.mipmap.ic_launcher)
                    .setContentTitle("BeatVault v$cleanVer Available")
                    .setContentText(shortText)
                    .setStyle(NotificationCompat.BigTextStyle().bigText(expandedText))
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
        fun pickDestinationFolder() {
            if (!trustedAppOriginLoaded) return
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
        fun readClipboardText(): String {
            if (!trustedAppOriginLoaded) return ""
            var clipText = ""
            val latch = CountDownLatch(1)
            runOnUiThread {
                try {
                    val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
                    val clip = cm?.primaryClip
                    if (clip != null && clip.itemCount > 0) {
                        clipText = clip.getItemAt(0).coerceToText(this@MainActivity)?.toString() ?: ""
                    }
                } catch (_: Exception) {
                } finally {
                    latch.countDown()
                }
            }
            try {
                latch.await(1200L, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
            }
            return clipText
        }

        @JavascriptInterface
        fun setPublicMusicSubfolder(subfolder: String): String {
            if (!trustedAppOriginLoaded) return "{}"
            val display = StorageHelper.savePublicSubfolder(applicationContext, subfolder)
            val cleanSub = StorageHelper.getSavedPublicSubfolder(applicationContext)
            var resolvedDisplay = display
            var resolvedMode = "mediastore"
            try {
                val py = Python.getInstance()
                val bridge = py.getModule("mobile_server_bridge")
                val reqBody = JSONObject().put("public_subfolder", cleanSub).toString()
                val respRaw = bridge.callAttr("dispatch_api_json", "POST", "/api/set_storage_location", reqBody)?.toString()
                if (!respRaw.isNullOrBlank()) {
                    val respObj = JSONObject(respRaw)
                    val settings = respObj.optJSONObject("settings")
                    if (settings != null) {
                        val d = settings.optString("destination_display", "")
                        if (d.isNotBlank()) resolvedDisplay = d
                        if (!settings.optBoolean("export_public_music", true)) {
                            resolvedMode = "private"
                        }
                    }
                }
            } catch (_: Exception) {
            }
            return JSONObject().apply {
                put("custom_tree_uri", "")
                put("public_subfolder", cleanSub)
                put("destination_display", resolvedDisplay)
                put("mode", resolvedMode)
            }.toString()
        }

        @JavascriptInterface
        fun resetDestinationFolder(): String {
            if (!trustedAppOriginLoaded) return "{}"
            val display = StorageHelper.resetToDefaultLocation(applicationContext)
            val cleanSub = StorageHelper.getSavedPublicSubfolder(applicationContext)
            try {
                val py = Python.getInstance()
                val bridge = py.getModule("mobile_server_bridge")
                val reqBody = JSONObject().put("reset", true).toString()
                bridge.callAttr("dispatch_api_json", "POST", "/api/set_storage_location", reqBody)
            } catch (_: Exception) {
            }
            return JSONObject().apply {
                put("custom_tree_uri", "")
                put("public_subfolder", cleanSub)
                put("destination_display", display)
                put("mode", "mediastore")
            }.toString()
        }

        @JavascriptInterface
        fun setStorageMode(mode: String, subfolder: String = ""): String {
            if (!trustedAppOriginLoaded) return "{}"
            val cleanMode = mode.trim().lowercase()
            if (cleanMode == "private") {
                StorageHelper.savePrivateMode(applicationContext)
            } else if (cleanMode == "public" || cleanMode == "mediastore") {
                val targetSub = subfolder.ifBlank { StorageHelper.getSavedPublicSubfolder(applicationContext) }
                StorageHelper.savePublicSubfolder(applicationContext, targetSub)
            }
            try {
                val py = Python.getInstance()
                val bridge = py.getModule("mobile_server_bridge")
                val cfg = JSONObject(StorageHelper.getStorageConfigJson(applicationContext))
                val pyMode = when (cfg.optString("mode", "mediastore")) {
                    "private" -> "private"
                    "saf" -> "saf"
                    else -> "public"
                }
                val reqBody = JSONObject().apply {
                    put("mode", pyMode)
                    put("subfolder", cfg.optString("public_subfolder", "BeatVault"))
                    put("tree_uri", cfg.optString("custom_tree_uri", ""))
                    put("display_path", cfg.optString("destination_display", ""))
                }.toString()
                bridge.callAttr("dispatch_api_json", "POST", "/api/set_storage_mode", reqBody)
            } catch (_: Exception) {
            }
            return StorageHelper.getStorageConfigJson(applicationContext)
        }

        @JavascriptInterface
        fun getStorageSummary(): String {
            if (!trustedAppOriginLoaded) return "{}"
            return StorageHelper.getStorageConfigJson(applicationContext)
        }

        @JavascriptInterface
        fun showNativeToast(message: String) {
            if (!trustedAppOriginLoaded) return
            runOnUiThread {
                Toast.makeText(this@MainActivity, message, Toast.LENGTH_SHORT).show()
            }
        }

        @JavascriptInterface
        fun getPublicMusicPathHint(): String {
            if (!trustedAppOriginLoaded) return ""
            return StorageHelper.getSavedDisplayPath(applicationContext)
        }
    }
}
