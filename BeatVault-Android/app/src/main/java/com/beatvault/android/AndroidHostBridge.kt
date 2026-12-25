package com.beatvault.android

import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.media.MediaMetadataRetriever
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.util.Base64
import android.util.Log
import android.util.Size
import com.arthenica.ffmpegkit.FFmpegKit
import com.arthenica.ffmpegkit.ReturnCode
import org.json.JSONObject
import java.io.ByteArrayOutputStream

class AndroidHostBridge(private val context: Context) {

    companion object {
        private const val TAG = "BeatVaultHostBridge"
    }

    private fun quoteArg(value: String): String {
        return "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"") + "\""
    }

    fun convertAudio(inputPath: String, outputPath: String, codec: String, bitrate: String): Boolean {
        val normBitrate = bitrate.filter { it.isDigit() }.ifEmpty { "192" }
        val command = if (codec.lowercase() == "flac") {
            "-y -i ${quoteArg(inputPath)} -vn -sn -dn -c:a flac ${quoteArg(outputPath)}"
        } else {
            "-y -i ${quoteArg(inputPath)} -vn -sn -dn -c:a libmp3lame -b:a ${normBitrate}k ${quoteArg(outputPath)}"
        }

        val session = FFmpegKit.execute(command)
        val ok = ReturnCode.isSuccess(session.returnCode)
        if (!ok && !ReturnCode.isCancel(session.returnCode)) {
            Log.e(TAG, "FFmpegKit failed (${session.returnCode}): ${session.failStackTrace}")
        }
        return ok
    }

    fun cancelActiveFfmpeg() {
        try {
            FFmpegKit.cancel()
        } catch (_: Exception) {
        }
    }

    fun detectLeadingSilenceSec(inputPath: String): Double {
        if (inputPath.isBlank()) return 0.0
        return try {
            val command = "-v info -t 15 -i ${quoteArg(inputPath)} -af silencedetect=n=-45dB:d=0.35 -f null -"
            val session = FFmpegKit.execute(command)
            val logs = session.allLogsAsString ?: return 0.0
            val startMatch = Regex("""silence_start:\s*([0-9.]+)""").find(logs) ?: return 0.0
            val endMatch = Regex("""silence_end:\s*([0-9.]+)""").find(logs) ?: return 0.0
            val startVal = startMatch.groupValues[1].toDoubleOrNull() ?: return 0.0
            val endVal = endMatch.groupValues[1].toDoubleOrNull() ?: return 0.0
            if (startVal <= 0.15 && endVal >= 0.45) endVal else 0.0
        } catch (_: Exception) {
            0.0
        }
    }

    fun deleteMediaStoreTrack(fileName: String, subfolder: String, storedUriStr: String): Boolean {
        return StorageHelper.deleteMediaStoreAudio(context, fileName, subfolder, storedUriStr)
    }

    fun queryOwnedMediaStoreAudioJson(subfolder: String): String {
        return StorageHelper.queryOwnedMediaStoreAudioJson(context, subfolder)
    }

    fun exportToMediaStore(filePath: String, title: String, artist: String, album: String): String? {
        return StorageHelper.exportAudioToPublicMusic(context, filePath, title, artist, album)
    }

    fun exportToDestination(
        filePath: String,
        title: String,
        artist: String,
        album: String,
        treeUriStr: String,
        subfolder: String
    ): String? {
        return StorageHelper.exportAudioToPublicMusic(
            context = context,
            localFilePath = filePath,
            title = title,
            artist = artist,
            album = album,
            treeUriStr = treeUriStr,
            subfolder = subfolder
        )
    }

    fun exportCompanionToTree(filePath: String, treeUriStr: String, mimeType: String): String? {
        return StorageHelper.exportFileToTree(context, filePath, treeUriStr, mimeType)
    }

    fun listSafAudioFilesJson(treeUriStr: String): String {
        return StorageHelper.listAudioFilesInTreeJson(context, treeUriStr)
    }

    fun copySafUriToFile(docUriStr: String, destPath: String): Boolean {
        return StorageHelper.copyContentUriToFile(context, docUriStr, destPath)
    }

    fun resolveContentUriMetaJson(docUriStr: String): String {
        return StorageHelper.resolveContentUriMetaJson(context, docUriStr)
    }

    private fun normalizeCoverBytesForWeb(rawBytes: ByteArray): Pair<ByteArray, String>? {
        if (rawBytes.isEmpty()) return null
        val isPng = rawBytes.size >= 4 &&
            rawBytes[0] == 0x89.toByte() && rawBytes[1] == 0x50.toByte() &&
            rawBytes[2] == 0x4E.toByte() && rawBytes[3] == 0x47.toByte()
        val isJpeg = rawBytes.size >= 2 &&
            rawBytes[0] == 0xFF.toByte() && rawBytes[1] == 0xD8.toByte()
        val isWebp = rawBytes.size >= 12 &&
            rawBytes[0] == 'R'.code.toByte() && rawBytes[1] == 'I'.code.toByte() &&
            rawBytes[2] == 'F'.code.toByte() && rawBytes[3] == 'F'.code.toByte() &&
            rawBytes[8] == 'W'.code.toByte() && rawBytes[9] == 'E'.code.toByte() &&
            rawBytes[10] == 'B'.code.toByte() && rawBytes[11] == 'P'.code.toByte()

        if ((isJpeg || isPng) && rawBytes.size <= 320 * 1024) {
            return Pair(rawBytes, if (isPng) "image/png" else "image/jpeg")
        }

        // Downsample/re-encode oversized bitmaps or WebP artwork cleanly to JPEG
        try {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, bounds)
            val maxSide = maxOf(bounds.outWidth, bounds.outHeight)
            var sample = 1
            while (maxSide > 0 && (maxSide / sample) > 720) {
                sample *= 2
            }
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            val bmp = BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, opts)
            if (bmp != null) {
                val scale = if (maxOf(bmp.width, bmp.height) > 400) 400f / maxOf(bmp.width, bmp.height) else 1f
                val outBmp = if (scale < 1f) {
                    Bitmap.createScaledBitmap(
                        bmp,
                        (bmp.width * scale).toInt().coerceAtLeast(1),
                        (bmp.height * scale).toInt().coerceAtLeast(1),
                        true
                    )
                } else {
                    bmp
                }
                val baos = ByteArrayOutputStream()
                outBmp.compress(Bitmap.CompressFormat.JPEG, 86, baos)
                if (outBmp !== bmp && !outBmp.isRecycled) outBmp.recycle()
                if (!bmp.isRecycled) bmp.recycle()
                val encoded = baos.toByteArray()
                if (encoded.isNotEmpty()) {
                    return Pair(encoded, "image/jpeg")
                }
            }
        } catch (_: Exception) {
        }

        if (isWebp) return Pair(rawBytes, "image/webp")
        if (isPng) return Pair(rawBytes, "image/png")
        return Pair(rawBytes, "image/jpeg")
    }

    fun extractUriCoverJson(docUriStr: String): String {
        val obj = JSONObject()
        obj.put("found", false)
        if (docUriStr.isBlank() || !docUriStr.startsWith("content://")) return obj.toString()
        val uri = try { Uri.parse(docUriStr) } catch (_: Exception) { return obj.toString() }

        var mmr: MediaMetadataRetriever? = null
        try {
            mmr = MediaMetadataRetriever()
            mmr.setDataSource(context, uri)
            val embedded = mmr.embeddedPicture
            if (embedded != null && embedded.isNotEmpty()) {
                val norm = normalizeCoverBytesForWeb(embedded)
                if (norm != null) {
                    obj.put("found", true)
                    obj.put("mime", norm.second)
                    obj.put("data_b64", Base64.encodeToString(norm.first, Base64.NO_WRAP))
                    return obj.toString()
                }
            }
        } catch (_: Exception) {
        } finally {
            try { mmr?.release() } catch (_: Exception) {}
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            try {
                val bmp = context.contentResolver.loadThumbnail(uri, Size(400, 400), null)
                val baos = ByteArrayOutputStream()
                bmp.compress(Bitmap.CompressFormat.JPEG, 86, baos)
                val bytes = baos.toByteArray()
                if (!bmp.isRecycled) bmp.recycle()
                if (bytes.isNotEmpty()) {
                    obj.put("found", true)
                    obj.put("mime", "image/jpeg")
                    obj.put("data_b64", Base64.encodeToString(bytes, Base64.NO_WRAP))
                    return obj.toString()
                }
            } catch (_: Exception) {
            }
        }
        return obj.toString()
    }

    fun deleteSafFile(audioDocUriStr: String, lrcDocUriStr: String): Boolean {
        return StorageHelper.deleteSafDocument(context, audioDocUriStr, lrcDocUriStr)
    }

    fun getStorageConfigJson(): String {
        return StorageHelper.getStorageConfigJson(context)
    }

    fun setPublicSubfolder(subfolder: String): String {
        StorageHelper.savePublicSubfolder(context, subfolder)
        return StorageHelper.getStorageConfigJson(context)
    }

    fun updateNotification(active: Boolean, message: String, current: Int, total: Int) {
        try {
            if (!active) {
                context.stopService(Intent(context, DownloadForegroundService::class.java))
                val nm = context.getSystemService(android.app.NotificationManager::class.java)
                nm?.cancel(DownloadForegroundService.NOTIFICATION_ID)
                return
            }
            val intent = Intent(context, DownloadForegroundService::class.java).apply {
                action = DownloadForegroundService.ACTION_UPDATE
                putExtra(DownloadForegroundService.EXTRA_MESSAGE, message)
                putExtra(DownloadForegroundService.EXTRA_CURRENT, current)
                putExtra(DownloadForegroundService.EXTRA_TOTAL, total)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        } catch (e: Exception) {
            Log.w(TAG, "Notification update skipped: ${e.message}")
        }
    }

    fun readAssetBase64(relPath: String): String? {
        return try {
            val bytes = context.assets.open(relPath).use { it.readBytes() }
            Base64.encodeToString(bytes, Base64.NO_WRAP)
        } catch (_: Exception) {
            null
        }
    }

    fun getNetworkJson(): String {
        val obj = JSONObject()
        try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
            val network = cm.activeNetwork
            val caps = cm.getNetworkCapabilities(network)
            val connected = caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            val isWifi = caps != null && (
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                    caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)
                )
            val isMetered = cm.isActiveNetworkMetered
            obj.put("connected", connected)
            obj.put("is_wifi", isWifi)
            obj.put("is_metered", isMetered)
        } catch (e: Exception) {
            obj.put("connected", true)
            obj.put("is_wifi", true)
            obj.put("is_metered", false)
        }
        return obj.toString()
    }
}
