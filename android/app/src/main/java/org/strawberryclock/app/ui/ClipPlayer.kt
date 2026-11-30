package org.strawberryclock.app.ui

import android.content.Context
import androidx.annotation.OptIn
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.ProgressiveMediaSource
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow

/** Plays one voice clip at a time (Ogg Opus from GET /clips/<id>.ogg). */
@OptIn(UnstableApi::class)
class ClipPlayer(context: Context) {
    private val app = context.applicationContext
    private var player: ExoPlayer? = null

    private val _current = MutableStateFlow<String?>(null)
    /** Ask id whose clip is loaded/playing, or null. */
    val current = _current.asStateFlow()

    private val _failed = MutableStateFlow<String?>(null)
    val failed = _failed.asStateFlow()

    private fun ensure(): ExoPlayer = player ?: ExoPlayer.Builder(app).build().also { p ->
        p.addListener(object : Player.Listener {
            override fun onPlaybackStateChanged(state: Int) {
                if (state == Player.STATE_ENDED) _current.value = null
            }
            override fun onPlayerError(error: PlaybackException) {
                _failed.value = _current.value
                _current.value = null
            }
        })
        player = p
    }

    fun toggle(id: String, url: String, headers: Map<String, String>) {
        if (_current.value == id) { stop(); return }
        val p = ensure()
        val factory = DefaultHttpDataSource.Factory()
            .setDefaultRequestProperties(headers)
            .setConnectTimeoutMs(5000)
            .setReadTimeoutMs(15000)
        val source = ProgressiveMediaSource.Factory(factory).createMediaSource(MediaItem.fromUri(url))
        _failed.value = null
        _current.value = id
        p.setMediaSource(source)
        p.prepare()
        p.play()
    }

    /** 0..1 progress of the current clip. */
    fun progress(): Float {
        val p = player ?: return 0f
        val d = p.duration
        return if (d > 0) (p.currentPosition.toFloat() / d).coerceIn(0f, 1f) else 0f
    }

    fun stop() {
        player?.stop()
        _current.value = null
    }

    fun release() {
        player?.release()
        player = null
        _current.value = null
    }
}
