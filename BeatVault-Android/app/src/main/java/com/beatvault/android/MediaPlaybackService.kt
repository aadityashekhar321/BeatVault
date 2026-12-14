package com.beatvault.android

import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat

object PlaybackCommandBus {
    @Volatile
    var listener: ((String) -> Unit)? = null

    fun dispatch(command: String) {
        listener?.invoke(command)
    }
}

class MediaPlaybackService : Service() {

    companion object {
        const val ACTION_START = "com.beatvault.android.MEDIA_START"
        const val ACTION_PAUSE = "com.beatvault.android.MEDIA_PAUSE"
        const val ACTION_STOP = "com.beatvault.android.MEDIA_STOP"
        const val ACTION_TOGGLE = "com.beatvault.android.MEDIA_TOGGLE"
        const val ACTION_NEXT = "com.beatvault.android.MEDIA_NEXT"
        const val ACTION_PREV = "com.beatvault.android.MEDIA_PREV"
        const val EXTRA_TITLE = "extra_title"
        const val EXTRA_ARTIST = "extra_artist"
        const val EXTRA_PLAYING = "extra_playing"
        const val NOTIFICATION_ID = 4210

        @Volatile
        var isRunning: Boolean = false
    }

    private var wakeLock: PowerManager.WakeLock? = null
    private var currentTitle: String = "BeatVault"
    private var currentArtist: String = "Playing Audio"
    private var isPlaying: Boolean = false

    override fun onCreate() {
        super.onCreate()
        isRunning = true
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                releaseWakeLock()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_TOGGLE -> {
                PlaybackCommandBus.dispatch("toggle")
            }
            ACTION_NEXT -> {
                PlaybackCommandBus.dispatch("next")
            }
            ACTION_PREV -> {
                PlaybackCommandBus.dispatch("prev")
            }
            ACTION_PAUSE -> {
                isPlaying = false
                currentTitle = intent.getStringExtra(EXTRA_TITLE) ?: currentTitle
                currentArtist = intent.getStringExtra(EXTRA_ARTIST) ?: currentArtist
                releaseWakeLock()
                startOrUpdateForeground()
            }
            else -> {
                isPlaying = intent?.getBooleanExtra(EXTRA_PLAYING, true) ?: true
                currentTitle = intent?.getStringExtra(EXTRA_TITLE) ?: currentTitle
                currentArtist = intent?.getStringExtra(EXTRA_ARTIST) ?: currentArtist
                if (isPlaying) acquireWakeLock() else releaseWakeLock()
                startOrUpdateForeground()
            }
        }
        return START_NOT_STICKY
    }

    private fun startOrUpdateForeground() {
        val notif = buildNotification()
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(
                    NOTIFICATION_ID,
                    notif,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
                )
            } else {
                startForeground(NOTIFICATION_ID, notif)
            }
        } catch (_: Exception) {
            releaseWakeLock()
            stopSelf()
        }
    }

    private fun actionPendingIntent(action: String, reqCode: Int): PendingIntent {
        val i = Intent(this, MediaPlaybackService::class.java).apply { this.action = action }
        return PendingIntent.getService(
            this,
            reqCode,
            i,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
    }

    private fun buildNotification() =
        NotificationCompat.Builder(this, BeatVaultApplication.CHANNEL_ID_MEDIA)
            .setSmallIcon(android.R.drawable.ic_media_play)
            .setContentTitle(currentTitle)
            .setContentText(currentArtist)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setOngoing(isPlaying)
            .setOnlyAlertOnce(true)
            .setStyle(
                androidx.media.app.NotificationCompat.MediaStyle()
                    .setShowActionsInCompactView(0, 1, 2)
            )
            .apply {
                val openIntent = Intent(this@MediaPlaybackService, MainActivity::class.java)
                val openPending = PendingIntent.getActivity(
                    this@MediaPlaybackService,
                    20,
                    openIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                setContentIntent(openPending)
                addAction(android.R.drawable.ic_media_previous, "Previous", actionPendingIntent(ACTION_PREV, 21))
                addAction(
                    if (isPlaying) android.R.drawable.ic_media_pause else android.R.drawable.ic_media_play,
                    if (isPlaying) "Pause" else "Play",
                    actionPendingIntent(ACTION_TOGGLE, 22)
                )
                addAction(android.R.drawable.ic_media_next, "Next", actionPendingIntent(ACTION_NEXT, 23))
            }
            .build()

    private fun acquireWakeLock() {
        try {
            if (wakeLock == null) {
                val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "BeatVault::PlaybackWakeLock")
                wakeLock?.setReferenceCounted(false)
            }
            wakeLock?.acquire(45 * 60 * 1000L)
        } catch (_: Exception) {
        }
    }

    private fun releaseWakeLock() {
        try {
            if (wakeLock?.isHeld == true) {
                wakeLock?.release()
            }
        } catch (_: Exception) {
        }
    }

    override fun onDestroy() {
        isRunning = false
        releaseWakeLock()
        try {
            stopForeground(STOP_FOREGROUND_REMOVE)
        } catch (_: Exception) {
        }
        super.onDestroy()
    }
}
