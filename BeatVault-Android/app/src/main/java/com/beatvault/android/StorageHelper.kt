package com.beatvault.android

import android.content.ClipData
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.util.Log
import androidx.core.content.FileProvider
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.URLDecoder
import java.security.MessageDigest

object StorageHelper {
    private const val TAG = "BeatVaultStorage"
    private const val PREFS_NAME = "beatvault_storage_prefs"
    private const val KEY_TREE_URI = "custom_tree_uri"
    private const val KEY_DISPLAY_PATH = "destination_display"
    private const val KEY_PUBLIC_SUBFOLDER = "public_subfolder"
    private const val KEY_STORAGE_MODE = "storage_mode"

    fun sanitizeSubfolder(raw: String?): String {
        val cleaned = (raw ?: "BeatVault")
            .replace('\\', '/')
            .replace("..", "")
            .trim()
            .trim('/')
            .replace(Regex("[:*?\"<>|]"), "")
            .replace(Regex("/+"), "/")
        val segments = cleaned.split('/')
            .map { it.trim() }
            .filter { seg -> seg.isNotEmpty() && !seg.all { ch -> ch == '.' } }
        return if (segments.isEmpty()) "BeatVault" else segments.joinToString("/")
    }

    fun getDefaultMusicDir(context: Context): File {
        val base = context.getExternalFilesDir(Environment.DIRECTORY_MUSIC) ?: context.filesDir
        val dir = File(base, "BeatVault")
        if (!dir.exists()) {
            dir.mkdirs()
        }
        return dir
    }

    fun getSavedTreeUri(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val uriStr = prefs.getString(KEY_TREE_URI, "") ?: ""
        if (uriStr.isBlank()) return ""
        return if (hasPersistedTreePermission(context, uriStr)) uriStr else ""
    }

    fun getSavedPublicSubfolder(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return sanitizeSubfolder(prefs.getString(KEY_PUBLIC_SUBFOLDER, "BeatVault"))
    }

    fun getSavedStorageMode(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val rawMode = (prefs.getString(KEY_STORAGE_MODE, "") ?: "").lowercase()
        if (rawMode == "private") return "private"
        val treeUri = getSavedTreeUri(context)
        return if (treeUri.isNotBlank()) "saf" else "mediastore"
    }

    fun getSavedDisplayPath(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        if (getSavedStorageMode(context) == "private") {
            return "Private App Vault"
        }
        val treeUri = getSavedTreeUri(context)
        if (treeUri.isNotBlank()) {
            val savedLabel = prefs.getString(KEY_DISPLAY_PATH, "") ?: ""
            return if (savedLabel.isNotBlank()) savedLabel else describeTreeUri(Uri.parse(treeUri))
        }
        return "Music/${getSavedPublicSubfolder(context)}"
    }

    fun getStorageConfigJson(context: Context): String {
        val mode = getSavedStorageMode(context)
        val treeUri = if (mode == "saf") getSavedTreeUri(context) else ""
        val sub = getSavedPublicSubfolder(context)
        val display = getSavedDisplayPath(context)
        return JSONObject().apply {
            put("custom_tree_uri", treeUri)
            put("public_subfolder", sub)
            put("destination_display", display)
            put("mode", mode)
        }.toString()
    }

    fun saveChosenTreeUri(context: Context, treeUri: Uri): String {
        val label = describeTreeUri(treeUri)
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_STORAGE_MODE, "saf")
            .putString(KEY_TREE_URI, treeUri.toString())
            .putString(KEY_DISPLAY_PATH, label)
            .apply()
        return label
    }

    fun savePublicSubfolder(context: Context, rawSubfolder: String): String {
        val sub = sanitizeSubfolder(rawSubfolder)
        val display = "Music/$sub"
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_STORAGE_MODE, "public")
            .remove(KEY_TREE_URI)
            .putString(KEY_PUBLIC_SUBFOLDER, sub)
            .putString(KEY_DISPLAY_PATH, display)
            .apply()
        return display
    }

    fun savePrivateMode(context: Context): String {
        val display = "Private App Vault"
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_STORAGE_MODE, "private")
            .remove(KEY_TREE_URI)
            .putString(KEY_DISPLAY_PATH, display)
            .apply()
        return display
    }

    fun resetToDefaultLocation(context: Context): String {
        return savePublicSubfolder(context, "BeatVault")
    }

    fun hasPersistedTreePermission(context: Context, treeUriStr: String): Boolean {
        if (treeUriStr.isBlank()) return false
        return try {
            val target = Uri.parse(treeUriStr)
            context.contentResolver.persistedUriPermissions.any { perm ->
                perm.uri == target && perm.isWritePermission && perm.isReadPermission
            }
        } catch (_: Exception) {
            false
        }
    }

    fun describeTreeUri(treeUri: Uri): String {
        return try {
            val docId = DocumentsContract.getTreeDocumentId(treeUri) ?: return treeUri.toString()
            val decoded = URLDecoder.decode(docId, "UTF-8")
            val parts = decoded.split(":", limit = 2)
            val vol = parts.getOrElse(0) { "" }
            val rel = parts.getOrElse(1) { "" }.trim('/')
            val rootLabel = if (vol.equals("primary", ignoreCase = true)) {
                "Internal Storage"
            } else if (vol.isNotBlank()) {
                "Storage ($vol)"
            } else {
                "Phone Storage"
            }
            if (rel.isNotEmpty()) "$rootLabel/$rel" else rootLabel
        } catch (_: Exception) {
            treeUri.lastPathSegment ?: "Custom Folder"
        }
    }

    private fun detectMime(fileName: String): String {
        val lower = fileName.lowercase()
        return when {
            lower.endsWith(".flac") -> "audio/flac"
            lower.endsWith(".m4a") -> "audio/mp4"
            lower.endsWith(".opus") -> "audio/opus"
            lower.endsWith(".ogg") -> "audio/ogg"
            lower.endsWith(".wav") -> "audio/wav"
            lower.endsWith(".lrc") -> "application/octet-stream"
            else -> "audio/mpeg"
        }
    }

    private fun findChildDocumentUri(context: Context, treeUri: Uri, displayName: String): Uri? {
        val treeDocId = DocumentsContract.getTreeDocumentId(treeUri)
        val childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, treeDocId)
        val projection = arrayOf(
            DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_DISPLAY_NAME
        )
        context.contentResolver.query(childrenUri, projection, null, null, null)?.use { cursor ->
            val idIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_DOCUMENT_ID)
            val nameIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_DISPLAY_NAME)
            while (cursor.moveToNext()) {
                val childName = if (nameIdx >= 0) cursor.getString(nameIdx) else ""
                if (childName == displayName && idIdx >= 0) {
                    val childId = cursor.getString(idIdx)
                    return DocumentsContract.buildDocumentUriUsingTree(treeUri, childId)
                }
            }
        }
        return null
    }

    fun exportFileToTree(
        context: Context,
        localFilePath: String,
        treeUriStr: String,
        overrideMime: String? = null
    ): String? {
        if (treeUriStr.isBlank()) return null
        val srcFile = File(localFilePath)
        if (!srcFile.exists() || srcFile.length() <= 0L) return null

        return try {
            val treeUri = Uri.parse(treeUriStr)
            val treeDocId = DocumentsContract.getTreeDocumentId(treeUri)
            val parentDocUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, treeDocId)
            val resolver = context.contentResolver
            val mime = overrideMime?.takeIf { it.isNotBlank() } ?: detectMime(srcFile.name)

            val existingUri = findChildDocumentUri(context, treeUri, srcFile.name)
            val stageName = if (existingUri != null) {
                ".bvtmp_${System.currentTimeMillis()}_${srcFile.name}"
            } else {
                srcFile.name
            }
            val createdUri = DocumentsContract.createDocument(resolver, parentDocUri, mime, stageName)
                ?: return null

            try {
                val out = resolver.openOutputStream(createdUri, "w")
                    ?: throw IllegalStateException("Unable to open SAF output stream")
                out.use { outStream ->
                    srcFile.inputStream().use { inStream ->
                        inStream.copyTo(outStream)
                    }
                }
            } catch (writeErr: Exception) {
                try {
                    DocumentsContract.deleteDocument(resolver, createdUri)
                } catch (_: Exception) {
                }
                throw writeErr
            }

            var finalUri = createdUri
            if (existingUri != null) {
                try {
                    DocumentsContract.deleteDocument(resolver, existingUri)
                } catch (_: Exception) {
                }
                try {
                    DocumentsContract.renameDocument(resolver, createdUri, srcFile.name)?.let { renamed ->
                        finalUri = renamed
                    }
                } catch (_: Exception) {
                }
            }

            finalUri.toString()
        } catch (e: Exception) {
            Log.e(TAG, "SAF tree export failed: ${e.message}")
            null
        }
    }

    fun exportAudioToPublicMusic(
        context: Context,
        localFilePath: String,
        title: String,
        artist: String,
        album: String,
        treeUriStr: String = "",
        subfolder: String = ""
    ): String? {
        val activeTree = treeUriStr.ifBlank { getSavedTreeUri(context) }
        if (activeTree.isNotBlank()) {
            return exportFileToTree(context, localFilePath, activeTree)
        }

        val srcFile = File(localFilePath)
        if (!srcFile.exists() || srcFile.length() <= 0L) return null
        val safeSub = sanitizeSubfolder(subfolder.ifBlank { getSavedPublicSubfolder(context) })
        val mime = detectMime(srcFile.name)

        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val relPath = "${Environment.DIRECTORY_MUSIC}/$safeSub"
                val values = ContentValues().apply {
                    put(MediaStore.Audio.Media.DISPLAY_NAME, srcFile.name)
                    put(MediaStore.Audio.Media.MIME_TYPE, mime)
                    put(MediaStore.Audio.Media.RELATIVE_PATH, relPath)
                    put(MediaStore.Audio.Media.IS_MUSIC, 1)
                    if (title.isNotBlank()) put(MediaStore.Audio.Media.TITLE, title)
                    if (artist.isNotBlank()) put(MediaStore.Audio.Media.ARTIST, artist)
                    if (album.isNotBlank()) put(MediaStore.Audio.Media.ALBUM, album)
                    put(MediaStore.Audio.Media.IS_PENDING, 1)
                }

                val resolver = context.contentResolver
                val collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)

                val uri: Uri = resolver.insert(collection, values) ?: return null
                try {
                    val out = resolver.openOutputStream(uri)
                        ?: throw IllegalStateException("Unable to open MediaStore output stream")
                    out.use { outStream ->
                        srcFile.inputStream().use { inStream ->
                            inStream.copyTo(outStream)
                        }
                    }

                    values.clear()
                    values.put(MediaStore.Audio.Media.IS_PENDING, 0)
                    resolver.update(uri, values, null, null)

                    // Deduplicate/remove any pre-existing MediaStore rows only AFTER new copy succeeds
                    val newRowId = uri.lastPathSegment?.toLongOrNull() ?: -1L
                    try {
                        val sel = "${MediaStore.Audio.Media.DISPLAY_NAME} = ? AND (${MediaStore.Audio.Media.RELATIVE_PATH} = ? OR ${MediaStore.Audio.Media.RELATIVE_PATH} = ?)"
                        val selArgs = arrayOf(srcFile.name, relPath, "$relPath/")
                        resolver.query(collection, arrayOf(MediaStore.Audio.Media._ID), sel, selArgs, null)?.use { c ->
                            val idCol = c.getColumnIndex(MediaStore.Audio.Media._ID)
                            while (c.moveToNext()) {
                                if (idCol >= 0) {
                                    val oldId = c.getLong(idCol)
                                    if (oldId != newRowId) {
                                        val oldUri = Uri.withAppendedPath(collection, oldId.toString())
                                        resolver.delete(oldUri, null, null)
                                    }
                                }
                            }
                        }
                    } catch (_: Exception) {
                    }
                    uri.toString()
                } catch (copyErr: Exception) {
                    try {
                        resolver.delete(uri, null, null)
                    } catch (_: Exception) {
                    }
                    throw copyErr
                }
            } else {
                @Suppress("DEPRECATION")
                val publicDir = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC),
                    safeSub
                )
                if (!publicDir.exists()) publicDir.mkdirs()
                val destFile = File(publicDir, srcFile.name)
                srcFile.copyTo(destFile, overwrite = true)
                val lrcSrc = File(srcFile.parentFile, "${srcFile.nameWithoutExtension}.lrc")
                if (lrcSrc.exists() && lrcSrc.length() > 0L) {
                    try {
                        lrcSrc.copyTo(File(publicDir, lrcSrc.name), overwrite = true)
                    } catch (_: Exception) {
                    }
                }
                MediaScannerConnection.scanFile(context, arrayOf(destFile.absolutePath), arrayOf(mime), null)
                destFile.absolutePath
            }
        } catch (e: Exception) {
            Log.w(TAG, "Public Music export failed: ${e.message}")
            null
        }
    }

    fun listAudioFilesInTreeJson(context: Context, treeUriStr: String): String {
        val result = JSONArray()
        if (treeUriStr.isBlank()) return result.toString()
        val audioExts = setOf(".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus")

        try {
            val treeUri = Uri.parse(treeUriStr)
            val treeDocId = DocumentsContract.getTreeDocumentId(treeUri)
            val childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, treeDocId)
            val projection = arrayOf(
                DocumentsContract.Document.COLUMN_DOCUMENT_ID,
                DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                DocumentsContract.Document.COLUMN_MIME_TYPE,
                DocumentsContract.Document.COLUMN_SIZE,
                DocumentsContract.Document.COLUMN_LAST_MODIFIED
            )

            val lrcMap = HashMap<String, String>()
            val audioItems = ArrayList<JSONObject>()

            context.contentResolver.query(childrenUri, projection, null, null, null)?.use { cursor ->
                val idIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_DOCUMENT_ID)
                val nameIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_DISPLAY_NAME)
                val mimeIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_MIME_TYPE)
                val sizeIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_SIZE)
                val modIdx = cursor.getColumnIndex(DocumentsContract.Document.COLUMN_LAST_MODIFIED)

                while (cursor.moveToNext()) {
                    val docId = if (idIdx >= 0) cursor.getString(idIdx) else continue
                    val name = if (nameIdx >= 0) cursor.getString(nameIdx) else ""
                    val mime = if (mimeIdx >= 0) cursor.getString(mimeIdx) else ""
                    if (mime == DocumentsContract.Document.MIME_TYPE_DIR || name.isBlank()) continue

                    val docUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, docId).toString()
                    val dotPos = name.lastIndexOf('.')
                    val ext = if (dotPos >= 0) name.substring(dotPos).lowercase() else ""
                    val stem = if (dotPos > 0) name.substring(0, dotPos).lowercase() else name.lowercase()

                    if (ext == ".lrc") {
                        lrcMap[stem] = docUri
                    } else if (ext in audioExts) {
                        val size = if (sizeIdx >= 0) cursor.getLong(sizeIdx) else 0L
                        val modified = if (modIdx >= 0) cursor.getLong(modIdx) else 0L
                        audioItems.add(
                            JSONObject().apply {
                                put("uri", docUri)
                                put("name", name)
                                put("stem_lower", stem)
                                put("mime_type", mime)
                                put("size_bytes", size)
                                put("last_modified_ms", modified)
                            }
                        )
                    }
                }
            }

            for (item in audioItems) {
                val stem = item.optString("stem_lower", "")
                val lrcUri = lrcMap[stem] ?: ""
                item.put("has_lrc", lrcUri.isNotEmpty())
                item.put("lrc_uri", lrcUri)
                item.remove("stem_lower")
                result.put(item)
            }
        } catch (e: Exception) {
            Log.e(TAG, "listAudioFilesInTreeJson failed: ${e.message}")
        }
        return result.toString()
    }

    fun copyContentUriToFile(context: Context, docUriStr: String, destPath: String): Boolean {
        if (docUriStr.isBlank() || destPath.isBlank()) return false
        val destFile = File(destPath)
        return try {
            destFile.parentFile?.mkdirs()
            val uri = Uri.parse(docUriStr)
            var copied = false
            context.contentResolver.openInputStream(uri)?.use { input ->
                destFile.outputStream().use { output ->
                    input.copyTo(output)
                }
                copied = true
            }
            if (!copied || !destFile.exists() || destFile.length() <= 0L) {
                try { destFile.delete() } catch (_: Exception) {}
                return false
            }
            true
        } catch (e: Exception) {
            try { destFile.delete() } catch (_: Exception) {}
            Log.e(TAG, "copyContentUriToFile failed: ${e.message}")
            false
        }
    }

    fun resolveContentUriMetaJson(context: Context, docUriStr: String): String {
        val result = JSONObject()
        result.put("found", false)
        if (docUriStr.isBlank() || !docUriStr.startsWith("content://")) {
            return result.toString()
        }
        return try {
            val uri = Uri.parse(docUriStr)
            val auth = uri.authority ?: ""
            val isMedia = auth == "media"
            val isExternalDocs = auth == "com.android.externalstorage.documents"
            if (!isMedia && !isExternalDocs) {
                return result.toString()
            }
            if (isExternalDocs) {
                val hasPerm = context.contentResolver.persistedUriPermissions.any { perm ->
                    val pStr = perm.uri.toString().trimEnd('/')
                    perm.isReadPermission && (docUriStr == pStr || docUriStr.startsWith("$pStr/"))
                }
                val savedTreeNorm = getSavedTreeUri(context).trimEnd('/')
                val matchesSaved = savedTreeNorm.isNotEmpty() &&
                    (docUriStr == savedTreeNorm || docUriStr.startsWith("$savedTreeNorm/"))
                if (!hasPerm && !matchesSaved) {
                    return result.toString()
                }
            }
            var displayName = ""
            var sizeBytes = 0L
            context.contentResolver.query(
                uri,
                arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE),
                null,
                null,
                null
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
                    if (nameIdx >= 0 && !cursor.isNull(nameIdx)) {
                        displayName = cursor.getString(nameIdx) ?: ""
                    }
                    if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) {
                        sizeBytes = cursor.getLong(sizeIdx)
                    }
                }
            }
            if (displayName.isBlank()) {
                displayName = uri.lastPathSegment?.substringAfterLast('/')?.substringAfterLast(':') ?: ""
            }
            if (sizeBytes <= 0L) {
                context.contentResolver.openFileDescriptor(uri, "r")?.use { pfd ->
                    if (pfd.statSize > 0L) {
                        sizeBytes = pfd.statSize
                    }
                }
            }
            result.put("found", displayName.isNotBlank() || sizeBytes > 0L)
            result.put("uri", docUriStr)
            result.put("name", displayName)
            result.put("size_bytes", sizeBytes)
            result.put("last_modified_ms", 0L)
            result.put("lrc_uri", "")
            result.toString()
        } catch (e: Exception) {
            Log.e(TAG, "resolveContentUriMetaJson failed: ${e.message}")
            result.put("found", false)
            result.toString()
        }
    }

    fun deleteMediaStoreAudio(
        context: Context,
        fileName: String,
        subfolder: String = "BeatVault",
        storedUriStr: String = ""
    ): Boolean {
        var deletedAny = false
        val resolver = context.contentResolver
        if (storedUriStr.startsWith("content://")) {
            try {
                if (resolver.delete(Uri.parse(storedUriStr), null, null) > 0) {
                    deletedAny = true
                }
            } catch (_: Exception) {
            }
        }
        val cleanName = fileName.trim()
        if (cleanName.isBlank()) return deletedAny
        val safeSub = sanitizeSubfolder(subfolder.ifBlank { getSavedPublicSubfolder(context) })

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val relPath = "${Environment.DIRECTORY_MUSIC}/$safeSub"
                val collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                val sel = "${MediaStore.Audio.Media.DISPLAY_NAME} = ? AND (${MediaStore.Audio.Media.RELATIVE_PATH} = ? OR ${MediaStore.Audio.Media.RELATIVE_PATH} = ?)"
                val selArgs = arrayOf(cleanName, relPath, "$relPath/")
                resolver.query(collection, arrayOf(MediaStore.Audio.Media._ID), sel, selArgs, null)?.use { c ->
                    val idCol = c.getColumnIndex(MediaStore.Audio.Media._ID)
                    while (c.moveToNext()) {
                        if (idCol >= 0) {
                            val rowId = c.getLong(idCol)
                            val rowUri = Uri.withAppendedPath(collection, rowId.toString())
                            if (resolver.delete(rowUri, null, null) > 0) {
                                deletedAny = true
                            }
                        }
                    }
                }
            } else {
                @Suppress("DEPRECATION")
                val publicFile = File(
                    File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC), safeSub),
                    cleanName
                )
                if (publicFile.exists() && publicFile.delete()) {
                    deletedAny = true
                    val publicLrc = File(publicFile.parentFile, "${publicFile.nameWithoutExtension}.lrc")
                    if (publicLrc.exists()) {
                        try { publicLrc.delete() } catch (_: Exception) {}
                    }
                    MediaScannerConnection.scanFile(context, arrayOf(publicFile.absolutePath), null, null)
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "deleteMediaStoreAudio warning: ${e.message}")
        }
        return deletedAny
    }

    fun queryOwnedMediaStoreAudioJson(context: Context, subfolder: String = "BeatVault"): String {
        val result = JSONArray()
        val safeSub = sanitizeSubfolder(subfolder.ifBlank { getSavedPublicSubfolder(context) })
        val audioExts = setOf(".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus")

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val expectedRel = "${Environment.DIRECTORY_MUSIC}/$safeSub"
                val collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                val projList = mutableListOf(
                    MediaStore.Audio.Media._ID,
                    MediaStore.Audio.Media.DISPLAY_NAME,
                    MediaStore.Audio.Media.MIME_TYPE,
                    MediaStore.Audio.Media.SIZE,
                    MediaStore.Audio.Media.DATE_MODIFIED,
                    MediaStore.Audio.Media.DURATION,
                    MediaStore.Audio.Media.TITLE,
                    MediaStore.Audio.Media.ARTIST,
                    MediaStore.Audio.Media.ALBUM,
                    MediaStore.Audio.Media.RELATIVE_PATH,
                    MediaStore.Audio.Media.IS_PENDING
                )
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    projList.add(MediaStore.Audio.Media.GENRE)
                }
                val projection = projList.toTypedArray()
                val cleanExpectedRel = expectedRel.trimEnd('/')
                val sel = "(${MediaStore.Audio.Media.IS_PENDING} = 0 OR ${MediaStore.Audio.Media.IS_PENDING} IS NULL) " +
                    "AND (${MediaStore.Audio.Media.RELATIVE_PATH} = ? OR ${MediaStore.Audio.Media.RELATIVE_PATH} LIKE ?)"
                val selArgs = arrayOf(cleanExpectedRel, "$cleanExpectedRel/%")
                context.contentResolver.query(
                    collection,
                    projection,
                    sel,
                    selArgs,
                    "${MediaStore.Audio.Media.DATE_MODIFIED} DESC"
                )?.use { c ->
                    val idCol = c.getColumnIndex(MediaStore.Audio.Media._ID)
                    val nameCol = c.getColumnIndex(MediaStore.Audio.Media.DISPLAY_NAME)
                    val mimeCol = c.getColumnIndex(MediaStore.Audio.Media.MIME_TYPE)
                    val sizeCol = c.getColumnIndex(MediaStore.Audio.Media.SIZE)
                    val modCol = c.getColumnIndex(MediaStore.Audio.Media.DATE_MODIFIED)
                    val durCol = c.getColumnIndex(MediaStore.Audio.Media.DURATION)
                    val titleCol = c.getColumnIndex(MediaStore.Audio.Media.TITLE)
                    val artistCol = c.getColumnIndex(MediaStore.Audio.Media.ARTIST)
                    val albumCol = c.getColumnIndex(MediaStore.Audio.Media.ALBUM)
                    val genreCol = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        c.getColumnIndex(MediaStore.Audio.Media.GENRE)
                    } else {
                        -1
                    }
                    val relCol = c.getColumnIndex(MediaStore.Audio.Media.RELATIVE_PATH)

                    while (c.moveToNext()) {
                        if (idCol < 0 || nameCol < 0) continue
                        val name = (c.getString(nameCol) ?: "").trim()
                        if (name.isBlank()) continue
                        val dotPos = name.lastIndexOf('.')
                        val ext = if (dotPos >= 0) name.substring(dotPos).lowercase() else ""
                        if (ext !in audioExts) continue

                        val rowRel = if (relCol >= 0) (c.getString(relCol) ?: "").trimEnd('/') else expectedRel
                        if (!rowRel.equals(expectedRel, ignoreCase = true)) continue

                        val rowId = c.getLong(idCol)
                        val rowUri = Uri.withAppendedPath(collection, rowId.toString()).toString()
                        val sizeBytes = if (sizeCol >= 0) c.getLong(sizeCol) else 0L
                        if (sizeBytes <= 0L) continue
                        val modMs = if (modCol >= 0) c.getLong(modCol) * 1000L else 0L
                        val durMs = if (durCol >= 0) c.getLong(durCol) else 0L

                        result.put(
                            JSONObject().apply {
                                put("uri", rowUri)
                                put("name", name)
                                put("mime_type", if (mimeCol >= 0) (c.getString(mimeCol) ?: detectMime(name)) else detectMime(name))
                                put("size_bytes", sizeBytes)
                                put("last_modified_ms", modMs)
                                put("duration_ms", durMs)
                                put("title", if (titleCol >= 0) (c.getString(titleCol) ?: "") else "")
                                put("artist", if (artistCol >= 0) (c.getString(artistCol) ?: "") else "")
                                put("album", if (albumCol >= 0) (c.getString(albumCol) ?: "") else "")
                                put("genre", if (genreCol >= 0) (c.getString(genreCol) ?: "") else "")
                                put("relative_path", rowRel)
                            }
                        )
                    }
                }
            } else {
                @Suppress("DEPRECATION")
                val publicDir = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC),
                    safeSub
                )
                if (publicDir.exists() && publicDir.isDirectory) {
                    val files = publicDir.listFiles()
                        ?.filter { it.isFile && it.length() > 0L && ".${it.extension.lowercase()}" in audioExts }
                        ?.sortedByDescending { it.lastModified() }
                        ?: emptyList()
                    for (f in files) {
                        result.put(
                            JSONObject().apply {
                                put("uri", f.absolutePath)
                                put("path", f.absolutePath)
                                put("name", f.name)
                                put("mime_type", detectMime(f.name))
                                put("size_bytes", f.length())
                                put("last_modified_ms", f.lastModified())
                                put("duration_ms", 0L)
                                put("title", "")
                                put("artist", "")
                                put("album", "")
                                put("relative_path", "${Environment.DIRECTORY_MUSIC}/$safeSub")
                            }
                        )
                    }
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "queryOwnedMediaStoreAudioJson warning: ${e.message}")
        }
        return result.toString()
    }

    fun deleteSafDocument(context: Context, audioDocUriStr: String, lrcDocUriStr: String = ""): Boolean {
        if (audioDocUriStr.isBlank()) return false
        val resolver = context.contentResolver
        val audioUri = Uri.parse(audioDocUriStr)

        // Resolve companion .lrc URI before deleting audio if caller omitted lrcDocUriStr
        var resolvedLrcUri = lrcDocUriStr.trim()
        if (resolvedLrcUri.isEmpty()) {
            try {
                var displayName = ""
                resolver.query(audioUri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                    val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (idx >= 0 && c.moveToFirst()) {
                        displayName = (c.getString(idx) ?: "").trim()
                    }
                }
                if (displayName.isNotEmpty()) {
                    val dotPos = displayName.lastIndexOf('.')
                    val stem = if (dotPos > 0) displayName.substring(0, dotPos) else displayName
                    if (stem.isNotEmpty()) {
                        findChildDocumentUri(context, audioUri, "$stem.lrc")?.let {
                            resolvedLrcUri = it.toString()
                        }
                    }
                }
            } catch (_: Exception) {
            }
        }

        var deleted = false
        try {
            deleted = DocumentsContract.deleteDocument(resolver, audioUri)
        } catch (e: Exception) {
            Log.w(TAG, "deleteSafDocument audio delete failed: ${e.message}")
        }

        if (resolvedLrcUri.isNotBlank()) {
            try {
                val lrcUri = Uri.parse(resolvedLrcUri)
                if (!DocumentsContract.deleteDocument(resolver, lrcUri)) {
                    resolver.delete(lrcUri, null, null)
                }
            } catch (e: Exception) {
                Log.w(TAG, "deleteSafDocument companion .lrc delete warning: ${e.message}")
            }
        }
        return deleted
    }

    private fun resolveContentAudioExt(context: Context, uri: Uri, title: String): String {
        try {
            context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                if (idx >= 0 && c.moveToFirst()) {
                    val name = (c.getString(idx) ?: "").trim()
                    val dot = name.lastIndexOf('.')
                    if (dot >= 0) {
                        val ext = name.substring(dot).lowercase()
                        if (ext in setOf(".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav")) {
                            return ext
                        }
                    }
                }
            }
        } catch (_: Exception) {
        }
        val resolverMime = (context.contentResolver.getType(uri) ?: "").lowercase()
        return when {
            resolverMime.contains("flac") -> ".flac"
            resolverMime.contains("mp4") || resolverMime.contains("m4a") -> ".m4a"
            resolverMime.contains("opus") -> ".opus"
            resolverMime.contains("ogg") -> ".ogg"
            resolverMime.contains("wav") -> ".wav"
            resolverMime.contains("mpeg") || resolverMime.contains("mp3") -> ".mp3"
            else -> if (title.lowercase().contains("flac")) ".flac" else ".mp3"
        }
    }

    private fun isDescendantOrSame(base: File?, target: File): Boolean {
        if (base == null) return false
        return try {
            val basePath = base.canonicalPath.trimEnd(File.separatorChar)
            val targetPath = target.canonicalPath
            targetPath == basePath || targetPath.startsWith(basePath + File.separatorChar)
        } catch (_: Exception) {
            false
        }
    }

    private fun isShareableAudioFile(context: Context, candidate: File): Boolean {
        val ext = candidate.extension.lowercase()
        if (ext !in setOf("mp3", "flac", "m4a", "opus", "ogg", "wav")) return false
        val defaultMusic = getDefaultMusicDir(context)
        val appFilesMusic = File(context.filesDir, "Music")
        val appFilesSafCache = File(File(context.filesDir, "cache"), "saf_cache")
        val safCache = File(context.cacheDir, "saf_cache")
        @Suppress("DEPRECATION")
        val publicMusic = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC)
        return isDescendantOrSame(defaultMusic, candidate) ||
            isDescendantOrSame(appFilesMusic, candidate) ||
            isDescendantOrSame(appFilesSafCache, candidate) ||
            isDescendantOrSame(safCache, candidate) ||
            isDescendantOrSame(publicMusic, candidate)
    }

    fun shareAudioFile(context: Context, filePathOrUri: String, title: String): Boolean {
        if (filePathOrUri.isBlank()) return false
        return try {
            val shareFile: File = if (filePathOrUri.startsWith("content://")) {
                val uri = Uri.parse(filePathOrUri)
                val auth = (uri.authority ?: "").lowercase()
                val savedTree = getSavedTreeUri(context).trimEnd('/')
                val allowedUri = auth == "media" ||
                    auth == "com.android.externalstorage.documents" ||
                    (savedTree.isNotBlank() && (filePathOrUri == savedTree || filePathOrUri.startsWith("$savedTree/")))
                if (!allowedUri) return false
                val digest = MessageDigest.getInstance("SHA-1")
                    .digest(filePathOrUri.toByteArray())
                    .joinToString("") { "%02x".format(it) }
                val safeTitle = title.replace(Regex("[^A-Za-z0-9._ -]"), "_").trim().ifBlank { digest }
                val ext = resolveContentAudioExt(context, uri, title)
                val shareDir = File(context.cacheDir, "share_tmp")
                shareDir.mkdirs()
                val staleCutoff = System.currentTimeMillis() - 5 * 60 * 1000L
                shareDir.listFiles()?.forEach { oldFile ->
                    if (oldFile.isFile && oldFile.lastModified() < staleCutoff) {
                        try {
                            oldFile.delete()
                        } catch (_: Exception) {
                        }
                    }
                }
                val staged = File(shareDir, "${safeTitle}_${System.currentTimeMillis()}$ext")
                if (!copyContentUriToFile(context, filePathOrUri, staged.absolutePath)) return false
                staged
            } else {
                val f = File(filePathOrUri).canonicalFile
                if (!f.exists() || !f.isFile || !isShareableAudioFile(context, f)) return false
                f
            }

            val uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                shareFile
            )
            val mime = detectMime(shareFile.name)
            val intent = Intent(Intent.ACTION_SEND).apply {
                type = mime
                putExtra(Intent.EXTRA_STREAM, uri)
                putExtra(Intent.EXTRA_SUBJECT, title)
                clipData = ClipData.newRawUri(title, uri)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            val chooser = Intent.createChooser(intent, "Share $title")
            chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_GRANT_READ_URI_PERMISSION)
            context.startActivity(chooser)
            true
        } catch (e: Exception) {
            Log.e(TAG, "Share audio error: ${e.message}")
            false
        }
    }

    fun shareImageDataUrl(context: Context, dataUrl: String, title: String): Boolean {
        val raw = dataUrl.trim()
        val prefix = "data:image/png;base64,"
        if (!raw.startsWith(prefix, ignoreCase = true)) return false
        val b64 = raw.substring(prefix.length)
        if (b64.isBlank() || b64.length > 11_000_000) return false
        return try {
            val bytes = android.util.Base64.decode(b64, android.util.Base64.DEFAULT)
            if (bytes.size < 8 ||
                bytes[0] != 0x89.toByte() ||
                bytes[1] != 0x50.toByte() ||
                bytes[2] != 0x4E.toByte() ||
                bytes[3] != 0x47.toByte()
            ) {
                return false
            }
            val safeTitle = title
                .replace(Regex("[^A-Za-z0-9_-]"), "_")
                .trim('_', ' ')
                .take(64)
                .ifBlank { "BeatVault-Lyric-Card" }
            val shareDir = File(context.cacheDir, "share_tmp")
            shareDir.mkdirs()
            val staleCutoff = System.currentTimeMillis() - 5 * 60 * 1000L
            shareDir.listFiles()?.forEach { oldFile ->
                if (oldFile.isFile && oldFile.lastModified() < staleCutoff) {
                    try {
                        oldFile.delete()
                    } catch (_: Exception) {
                    }
                }
            }
            val outFile = File(shareDir, "${safeTitle}_${System.currentTimeMillis()}.png")
            outFile.writeBytes(bytes)
            val uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                outFile
            )
            val intent = Intent(Intent.ACTION_SEND).apply {
                type = "image/png"
                putExtra(Intent.EXTRA_STREAM, uri)
                putExtra(Intent.EXTRA_SUBJECT, safeTitle)
                clipData = ClipData.newRawUri(safeTitle, uri)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            val chooser = Intent.createChooser(intent, "Share Lyric Card")
            chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_GRANT_READ_URI_PERMISSION)
            context.startActivity(chooser)
            true
        } catch (e: Exception) {
            Log.e(TAG, "Share image error: ${e.message}")
            false
        }
    }

    fun saveImageDataUrlToDownloads(context: Context, dataUrl: String, title: String): Boolean {
        val raw = dataUrl.trim()
        val prefix = "data:image/png;base64,"
        if (!raw.startsWith(prefix, ignoreCase = true)) return false
        val b64 = raw.substring(prefix.length)
        if (b64.isBlank() || b64.length > 11_000_000) return false
        return try {
            val bytes = android.util.Base64.decode(b64, android.util.Base64.DEFAULT)
            if (bytes.size < 8 ||
                bytes[0] != 0x89.toByte() ||
                bytes[1] != 0x50.toByte() ||
                bytes[2] != 0x4E.toByte() ||
                bytes[3] != 0x47.toByte()
            ) {
                return false
            }
            val safeTitle = title
                .replace(Regex("[^A-Za-z0-9_-]"), "_")
                .trim('_', ' ')
                .take(64)
                .ifBlank { "BeatVault-Card" }
            val fileName = "${safeTitle}_${System.currentTimeMillis()}.png"
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.Images.Media.DISPLAY_NAME, fileName)
                    put(MediaStore.Images.Media.MIME_TYPE, "image/png")
                    put(MediaStore.Images.Media.RELATIVE_PATH, "${Environment.DIRECTORY_PICTURES}/BeatVault")
                    put(MediaStore.Images.Media.IS_PENDING, 1)
                }
                val resolver = context.contentResolver
                val itemUri = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values) ?: return false
                var wrote = false
                try {
                    resolver.openOutputStream(itemUri)?.use { out ->
                        out.write(bytes)
                        out.flush()
                        wrote = true
                    }
                    if (!wrote) {
                        resolver.delete(itemUri, null, null)
                        return false
                    }
                    val finishVals = ContentValues().apply {
                        put(MediaStore.Images.Media.IS_PENDING, 0)
                    }
                    resolver.update(itemUri, finishVals, null, null)
                    true
                } catch (e: Exception) {
                    try { resolver.delete(itemUri, null, null) } catch (_: Exception) {}
                    throw e
                }
            } else {
                @Suppress("DEPRECATION")
                val picDir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_PICTURES), "BeatVault")
                picDir.mkdirs()
                val outFile = File(picDir, fileName)
                outFile.writeBytes(bytes)
                MediaScannerConnection.scanFile(context, arrayOf(outFile.absolutePath), arrayOf("image/png"), null)
                true
            }
        } catch (e: Exception) {
            Log.e(TAG, "Save PNG image error: ${e.message}")
            false
        }
    }
}
