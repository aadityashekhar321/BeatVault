package com.beatvault.android

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Log
import androidx.core.content.FileProvider
import java.io.File

object StorageHelper {
    private const val TAG = "BeatVaultStorage"

    fun getDefaultMusicDir(context: Context): File {
        val base = context.getExternalFilesDir(Environment.DIRECTORY_MUSIC) ?: context.filesDir
        val dir = File(base, "BeatVault")
        if (!dir.exists()) {
            dir.mkdirs()
        }
        return dir
    }

    fun exportAudioToPublicMusic(
        context: Context,
        localFilePath: String,
        title: String,
        artist: String,
        album: String
    ): String? {
        val srcFile = File(localFilePath)
        if (!srcFile.exists() || srcFile.length() <= 0L) return null

        val lower = srcFile.name.lowercase()
        val mime = when {
            lower.endsWith(".flac") -> "audio/flac"
            lower.endsWith(".m4a") -> "audio/mp4"
            lower.endsWith(".opus") -> "audio/opus"
            lower.endsWith(".ogg") -> "audio/ogg"
            lower.endsWith(".wav") -> "audio/wav"
            else -> "audio/mpeg"
        }

        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.Audio.Media.DISPLAY_NAME, srcFile.name)
                    put(MediaStore.Audio.Media.MIME_TYPE, mime)
                    put(MediaStore.Audio.Media.RELATIVE_PATH, Environment.DIRECTORY_MUSIC + "/BeatVault")
                    put(MediaStore.Audio.Media.IS_MUSIC, 1)
                    if (title.isNotBlank()) put(MediaStore.Audio.Media.TITLE, title)
                    if (artist.isNotBlank()) put(MediaStore.Audio.Media.ARTIST, artist)
                    if (album.isNotBlank()) put(MediaStore.Audio.Media.ALBUM, album)
                    put(MediaStore.Audio.Media.IS_PENDING, 1)
                }

                val resolver = context.contentResolver
                val collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                val uri: Uri = resolver.insert(collection, values) ?: return null

                resolver.openOutputStream(uri)?.use { outStream ->
                    srcFile.inputStream().use { inStream ->
                        inStream.copyTo(outStream)
                    }
                }

                values.clear()
                values.put(MediaStore.Audio.Media.IS_PENDING, 0)
                resolver.update(uri, values, null, null)
                uri.toString()
            } else {
                @Suppress("DEPRECATION")
                val publicDir = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC),
                    "BeatVault"
                )
                if (!publicDir.exists()) publicDir.mkdirs()
                val destFile = File(publicDir, srcFile.name)
                srcFile.copyTo(destFile, overwrite = true)
                MediaScannerConnection.scanFile(context, arrayOf(destFile.absolutePath), arrayOf(mime), null)
                Uri.fromFile(destFile).toString()
            }
        } catch (e: Exception) {
            Log.w(TAG, "Public Music export failed: ${e.message}")
            null
        }
    }

    fun shareAudioFile(context: Context, filePath: String, title: String): Boolean {
        val file = File(filePath)
        if (!file.exists()) return false
        return try {
            val uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                file
            )
            val mime = if (file.name.lowercase().endsWith(".flac")) "audio/flac" else "audio/mpeg"
            val intent = Intent(Intent.ACTION_SEND).apply {
                type = mime
                putExtra(Intent.EXTRA_STREAM, uri)
                putExtra(Intent.EXTRA_SUBJECT, title)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            val chooser = Intent.createChooser(intent, "Share $title")
            chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(chooser)
            true
        } catch (e: Exception) {
            Log.e(TAG, "Share audio error: ${e.message}")
            false
        }
    }
}
