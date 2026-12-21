package com.beatvault.android

import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import android.util.Base64
import android.util.Log
import com.arthenica.ffmpegkit.FFmpegKit
import com.arthenica.ffmpegkit.ReturnCode
import org.json.JSONObject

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
