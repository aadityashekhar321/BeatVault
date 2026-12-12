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
            val channel = NotificationChannel(
                CHANNEL_ID_DOWNLOADS,
                "BeatVault Downloads & Playback",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Shows progress while downloading and tagging songs on your device."
                setShowBadge(false)
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }
}
