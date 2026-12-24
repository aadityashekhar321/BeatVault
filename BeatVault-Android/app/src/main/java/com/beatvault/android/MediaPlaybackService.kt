package com.beatvault.android

import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.support.v4.media.MediaMetadataCompat
import android.support.v4.media.session.MediaSessionCompat
import android.support.v4.media.session.PlaybackStateCompat
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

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
    private var mediaSession: MediaSessionCompat? = null
    private var audioManager: AudioManager? = null
    private var focusRequest: AudioFocusRequest? = null
    private var hasAudioFocus: Boolean = false
    private var currentTitle: String = "BeatVault"
    private var currentArtist: String = "Playing Audio"
    private var isPlaying: Boolean = false

    private val focusChangeListener = AudioManager.OnAudioFocusChangeListener { focusChange ->
        when (focusChange) {
            AudioManager.AUDIOFOCUS_LOSS -> {
                hasAudioFocus = false
                if (isPlaying) {
                    PlaybackCommandBus.dispatch("pause")
                }
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> {
                if (isPlaying) {
                    PlaybackCommandBus.dispatch("pause")
                }
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                // Keep foreground state without abruptly stopping playback on transient system ducking
            }
            AudioManager.AUDIOFOCUS_GAIN -> {
                hasAudioFocus = true
            }
        }
    }

    private val becomingNoisyReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == AudioManager.ACTION_AUDIO_BECOMING_NOISY && isPlaying) {
                PlaybackCommandBus.dispatch("pause")
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        isRunning = true
        audioManager = getSystemService(Context.AUDIO_SERVICE) as? AudioManager
        mediaSession = MediaSessionCompat(this, "BeatVaultMediaSession").apply {
            setCallback(object : MediaSessionCompat.Callback() {
                override fun onPlay() {
                    if (!isPlaying) PlaybackCommandBus.dispatch("toggle")
                }

                override fun onPause() {
                    if (isPlaying) PlaybackCommandBus.dispatch("pause")
                }

                override fun onSkipToNext() {
                    PlaybackCommandBus.dispatch("next")
                }

                override fun onSkipToPrevious() {
                    PlaybackCommandBus.dispatch("prev")
                }

                override fun onStop() {
                    PlaybackCommandBus.dispatch("stop")
                    stopServiceCleanly()
                }
            })
            isActive = true
        }
        try {
            ContextCompat.registerReceiver(
                this,
                becomingNoisyReceiver,
                IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY),
                ContextCompat.RECEIVER_NOT_EXPORTED
            )
        } catch (_: Exception) {
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun stopServiceCleanly() {
        isPlaying = false
        isRunning = false
        abandonAudioFocus()
        releaseWakeLock()
        updateMediaSessionState()
        try {
            stopForeground(STOP_FOREGROUND_REMOVE)
        } catch (_: Exception) {
        }
        stopSelf()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                if (isPlaying) {
                    PlaybackCommandBus.dispatch("pause")
                }
                stopServiceCleanly()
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
                updateMediaSessionState()
                startOrUpdateForeground()
            }
            else -> {
                isPlaying = intent?.getBooleanExtra(EXTRA_PLAYING, true) ?: true
                currentTitle = intent?.getStringExtra(EXTRA_TITLE) ?: currentTitle
                currentArtist = intent?.getStringExtra(EXTRA_ARTIST) ?: currentArtist
                if (isPlaying) {
                    requestAudioFocus()
                    acquireWakeLock()
                } else {
                    releaseWakeLock()
                }
                updateMediaSessionState()
                startOrUpdateForeground()
            }
        }
        return START_NOT_STICKY
    }

    private fun requestAudioFocus() {
        val am = audioManager ?: return
        if (hasAudioFocus) return
        try {
            val res = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                val attrs = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build()
                val req = focusRequest ?: AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                    .setAudioAttributes(attrs)
                    .setAcceptsDelayedFocusGain(true)
                    .setOnAudioFocusChangeListener(focusChangeListener)
                    .build()
                    .also { focusRequest = it }
                am.requestAudioFocus(req)
            } else {
                @Suppress("DEPRECATION")
                am.requestAudioFocus(
                    focusChangeListener,
                    AudioManager.STREAM_MUSIC,
                    AudioManager.AUDIOFOCUS_GAIN
                )
            }
            hasAudioFocus = (res == AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        } catch (_: Exception) {
        }
    }

    private fun abandonAudioFocus() {
        val am = audioManager ?: return
        if (!hasAudioFocus && focusRequest == null) return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                focusRequest?.let { am.abandonAudioFocusRequest(it) }
            } else {
                @Suppress("DEPRECATION")
                am.abandonAudioFocus(focusChangeListener)
            }
        } catch (_: Exception) {
        }
        hasAudioFocus = false
    }

    private fun updateMediaSessionState() {
        val session = mediaSession ?: return
        try {
            session.setMetadata(
                MediaMetadataCompat.Builder()
                    .putString(MediaMetadataCompat.METADATA_KEY_TITLE, currentTitle)
                    .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, currentArtist)
                    .build()
            )
            val stateCode = if (isPlaying) PlaybackStateCompat.STATE_PLAYING else PlaybackStateCompat.STATE_PAUSED
            val actions = PlaybackStateCompat.ACTION_PLAY or
                PlaybackStateCompat.ACTION_PAUSE or
                PlaybackStateCompat.ACTION_PLAY_PAUSE or
                PlaybackStateCompat.ACTION_SKIP_TO_NEXT or
                PlaybackStateCompat.ACTION_SKIP_TO_PREVIOUS or
                PlaybackStateCompat.ACTION_STOP
            session.setPlaybackState(
                PlaybackStateCompat.Builder()
                    .setActions(actions)
                    .setState(stateCode, PlaybackStateCompat.PLAYBACK_POSITION_UNKNOWN, 1.0f)
                    .build()
            )
        } catch (_: Exception) {
        }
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
            .setDeleteIntent(actionPendingIntent(ACTION_STOP, 24))
            .setStyle(
                androidx.media.app.NotificationCompat.MediaStyle()
                    .also { style ->
                        mediaSession?.let { style.setMediaSession(it.sessionToken) }
                    }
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
        abandonAudioFocus()
        releaseWakeLock()
        try {
            unregisterReceiver(becomingNoisyReceiver)
        } catch (_: Exception) {
        }
        try {
            mediaSession?.isActive = false
            mediaSession?.release()
            mediaSession = null
        } catch (_: Exception) {
        }
        try {
            stopForeground(STOP_FOREGROUND_REMOVE)
        } catch (_: Exception) {
        }
        super.onDestroy()
    }
}
