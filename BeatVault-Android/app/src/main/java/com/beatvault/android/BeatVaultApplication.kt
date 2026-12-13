package com.beatvault.android

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform

class BeatVaultApplication : Application() {
    companion object {
        const val CHANNEL_ID_DOWNLOADS = "beatvault_downloads"
        const val CHANNEL_ID_MEDIA = "beatvault_playback"
        const val CHANNEL_ID_UPDATES = "beatvault_updates"
    }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(this))
        }
    }

    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            val dlChannel = NotificationChannel(
                CHANNEL_ID_DOWNLOADS,
                "BeatVault Downloads",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Shows progress while downloading and tagging songs on your device."
                setShowBadge(false)
            }
            val mediaChannel = NotificationChannel(
                CHANNEL_ID_MEDIA,
                "BeatVault Audio Playback",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Background playback controls while listening with screen off."
                setShowBadge(false)
                lockscreenVisibility = android.app.Notification.VISIBILITY_PUBLIC
            }
            val updatesChannel = NotificationChannel(
                CHANNEL_ID_UPDATES,
                "BeatVault App Updates",
                NotificationManager.IMPORTANCE_DEFAULT
            ).apply {
                description = "Notifies when a new BeatVault Android APK release is available."
            }
            nm?.createNotificationChannel(dlChannel)
            nm?.createNotificationChannel(mediaChannel)
            nm?.createNotificationChannel(updatesChannel)
        }
    }
}
