package com.beatvault.android

import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat

class DownloadForegroundService : Service() {

    companion object {
        const val ACTION_UPDATE = "com.beatvault.android.ACTION_UPDATE"
        const val ACTION_COMPLETE = "com.beatvault.android.ACTION_COMPLETE"
        const val ACTION_CANCEL_ALL = "com.beatvault.android.ACTION_CANCEL_ALL"
        const val EXTRA_MESSAGE = "extra_message"
        const val EXTRA_CURRENT = "extra_current"
        const val EXTRA_TOTAL = "extra_total"
        const val NOTIFICATION_ID = 4209
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_CANCEL_ALL -> {
                try {
                    val py = com.chaquo.python.Python.getInstance()
                    val bridge = py.getModule("mobile_server_bridge")
                    val apiObj = bridge.callAttr("get_api")
                    apiObj?.callAttr("cancel_download")
                } catch (_: Exception) {
                }
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
            ACTION_COMPLETE -> {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
            else -> {
                val msg = intent?.getStringExtra(EXTRA_MESSAGE) ?: "Downloading music to phone..."
                val current = intent?.getIntExtra(EXTRA_CURRENT, 0) ?: 0
                val total = intent?.getIntExtra(EXTRA_TOTAL, 0) ?: 0
                val notif = buildNotification(msg, current, total)
                try {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        startForeground(
                            NOTIFICATION_ID,
                            notif,
                            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
                        )
                    } else {
                        startForeground(NOTIFICATION_ID, notif)
                    }
                } catch (_: Exception) {
                    stopSelf()
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun buildNotification(message: String, current: Int, total: Int) =
        NotificationCompat.Builder(this, BeatVaultApplication.CHANNEL_ID_DOWNLOADS)
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle("BeatVault Studio")
            .setContentText(message)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .apply {
                if (total > 0) {
                    setProgress(total, current.coerceIn(0, total), false)
                } else {
                    setProgress(0, 0, true)
                }
                val openIntent = Intent(this@DownloadForegroundService, MainActivity::class.java)
                val openPending = PendingIntent.getActivity(
                    this@DownloadForegroundService,
                    1,
                    openIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                setContentIntent(openPending)

                val cancelIntent = Intent(this@DownloadForegroundService, DownloadForegroundService::class.java).apply {
                    action = ACTION_CANCEL_ALL
                }
                val cancelPending = PendingIntent.getService(
                    this@DownloadForegroundService,
                    2,
                    cancelIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                addAction(android.R.drawable.ic_menu_close_clear_cancel, "Cancel", cancelPending)
            }
            .build()
}
