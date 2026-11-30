package org.strawberryclock.app.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import org.strawberryclock.app.data.Ask
import org.strawberryclock.app.data.ClockApi
import org.strawberryclock.app.data.ClockException
import org.strawberryclock.app.data.ClockSettings
import org.strawberryclock.app.data.ClockStatus
import org.strawberryclock.app.data.Creation
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.util.LruCache
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.strawberryclock.app.data.FakeClockApi
import org.strawberryclock.app.data.Health
import org.strawberryclock.app.data.HttpClockApi
import org.strawberryclock.app.data.PlayKind
import org.strawberryclock.app.data.SettingsStore
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class AskLogState(
    val asks: List<Ask> = emptyList(),
    val nextBefore: String? = null,
    val loaded: Boolean = false,
    val refreshing: Boolean = false,
    val loadingMore: Boolean = false,
    val error: String? = null,
)

data class GalleryState(
    val items: List<Creation> = emptyList(),
    val loaded: Boolean = false,
    val refreshing: Boolean = false,
    val error: String? = null,
)

data class RemoteState(
    val status: ClockStatus? = null,
    val error: String? = null,
    val playing: Boolean = false,   // a /play request is in flight
    val pendingVolume: Boolean = false,
)

/** "demo" as the address uses the fake clock (handy for screenshots and UI work). */
fun apiFor(s: ClockSettings): ClockApi =
    if (s.address.trim().equals("demo", ignoreCase = true)) FakeClockApi() else HttpClockApi(s.address, s.token)

class AppViewModel(app: Application) : AndroidViewModel(app) {
    private val store = SettingsStore(app)

    private val _settings = MutableStateFlow(store.load())
    val settings = _settings.asStateFlow()

    private var api: ClockApi = apiFor(_settings.value)

    private val _remote = MutableStateFlow(RemoteState())
    val remote = _remote.asStateFlow()

    private val _log = MutableStateFlow(AskLogState())
    val log = _log.asStateFlow()

    private val _messages = MutableSharedFlow<String>(extraBufferCapacity = 4)
    val messages = _messages.asSharedFlow()

    val clips = ClipPlayer(app)

    private val _gallery = MutableStateFlow(GalleryState())
    val gallery = _gallery.asStateFlow()
    private val thumbs = object : LruCache<String, Bitmap>(24 * 1024 * 1024) {
        override fun sizeOf(key: String, value: Bitmap) = value.byteCount
    }

    fun saveSettings(s: ClockSettings) {
        store.save(s)
        _settings.value = store.load()
        api = apiFor(_settings.value)
        _remote.value = RemoteState()
        _log.value = AskLogState()
        _gallery.value = GalleryState()
        thumbs.evictAll()
        clips.stop()
    }

    /** Checks the address (health, no auth) and the token (status). */
    suspend fun testConnection(s: ClockSettings): Result<Health> = runCatching {
        val probe = apiFor(s)
        val h = probe.health()
        probe.status()
        h
    }

    // ---- Remote ----

    suspend fun pollStatus() {
        while (true) {
            refreshStatus()
            delay(3000)
        }
    }

    suspend fun refreshStatus() {
        try {
            val st = api.status()
            _remote.update { it.copy(status = st, error = null) }
        } catch (e: Exception) {
            _remote.update { it.copy(error = e.friendly()) }
        }
    }

    fun play(query: String, kind: PlayKind) {
        val q = query.trim()
        if (q.isEmpty() || _remote.value.playing) return
        _remote.update { it.copy(playing = true) }
        viewModelScope.launch {
            try {
                val r = api.play(q, kind)
                val what = r.title ?: r.query
                _messages.emit(if (kind == PlayKind.VIDEO) "Showing \"$what\" on the clock" else "Playing \"$what\"")
                refreshStatus()
            } catch (e: Exception) {
                _messages.emit(e.friendly())
            } finally {
                _remote.update { it.copy(playing = false) }
            }
        }
    }

    fun stop() = action { api.stop() }
    fun next() = action { api.next() }

    fun volume(up: Boolean) {
        _remote.update { it.copy(pendingVolume = true) }
        viewModelScope.launch {
            try {
                val v = api.volume(up)
                _remote.update { r -> r.copy(status = r.status?.copy(volume = v ?: r.status.volume)) }
            } catch (e: Exception) {
                _messages.emit(e.friendly())
            } finally {
                _remote.update { it.copy(pendingVolume = false) }
            }
        }
    }

    private fun action(block: suspend () -> Unit) {
        viewModelScope.launch {
            try {
                block()
                refreshStatus()
            } catch (e: Exception) {
                _messages.emit(e.friendly())
            }
        }
    }

    // ---- Ask log ----

    suspend fun pollAsks() {
        while (true) {
            refreshAsks(quiet = true)
            delay(10_000)
        }
    }

    fun pullRefresh() {
        viewModelScope.launch { refreshAsks(quiet = false) }
    }

    /** Fetches the newest page and merges it in front of anything already paged in. */
    suspend fun refreshAsks(quiet: Boolean) {
        if (!quiet) _log.update { it.copy(refreshing = true) }
        try {
            val page = api.asks(limit = 50)
            _log.update { st ->
                val ids = page.asks.map { it.id }.toHashSet()
                val oldest = page.asks.lastOrNull()?.id
                val older = if (st.nextBefore == null && st.asks.size <= page.asks.size || oldest == null) emptyList()
                    else st.asks.filter { it.id !in ids && it.id < oldest }
                st.copy(
                    asks = page.asks + older,
                    nextBefore = if (older.isEmpty()) page.nextBefore else st.nextBefore,
                    loaded = true, refreshing = false, error = null,
                )
            }
        } catch (e: Exception) {
            _log.update { it.copy(refreshing = false, loaded = true, error = e.friendly()) }
        }
    }

    fun loadMore() {
        val st = _log.value
        val before = st.nextBefore ?: return
        if (st.loadingMore) return
        _log.update { it.copy(loadingMore = true) }
        viewModelScope.launch {
            try {
                val page = api.asks(limit = 50, before = before)
                _log.update { s ->
                    val ids = s.asks.map { it.id }.toHashSet()
                    s.copy(asks = s.asks + page.asks.filter { it.id !in ids }, nextBefore = page.nextBefore, loadingMore = false)
                }
            } catch (e: Exception) {
                _log.update { it.copy(loadingMore = false) }
                _messages.emit(e.friendly())
            }
        }
    }

    fun deleteAsk(id: String) {
        viewModelScope.launch {
            try {
                api.deleteAsk(id)
                if (clips.current.value == id) clips.stop()
                _log.update { s -> s.copy(asks = s.asks.filter { it.id != id }) }
            } catch (e: Exception) {
                _messages.emit(e.friendly())
            }
        }
    }

    // ---- Pictures Strawberry drew ----

    fun refreshGallery(quiet: Boolean = false) {
        if (!quiet) _gallery.update { it.copy(refreshing = true) }
        viewModelScope.launch {
            try {
                val list = api.creations()
                _gallery.update { it.copy(items = list, loaded = true, refreshing = false, error = null) }
            } catch (e: Exception) {
                _gallery.update { it.copy(loaded = true, refreshing = false, error = e.friendly()) }
            }
        }
    }

    /** Decoded picture, cached. [maxPx] ~ the longest side wanted (thumbnails ~512, full ~1024). */
    suspend fun picture(c: Creation, maxPx: Int): Bitmap? {
        val key = "${c.id}@$maxPx"
        thumbs.get(key)?.let { return it }
        return try {
            val bytes = api.creationImage(c)
            withContext(Dispatchers.Default) {
                val b = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                BitmapFactory.decodeByteArray(bytes, 0, bytes.size, b)
                var s = 1
                while (maxOf(b.outWidth, b.outHeight) / (s * 2) >= maxPx) s *= 2
                BitmapFactory.decodeByteArray(bytes, 0, bytes.size, BitmapFactory.Options().apply { inSampleSize = s })
            }?.also { thumbs.put(key, it) }
        } catch (e: Exception) {
            null
        }
    }

    fun deleteCreation(id: String) {
        viewModelScope.launch {
            try {
                api.deleteCreation(id)
                _gallery.update { s -> s.copy(items = s.items.filter { it.id != id }) }
            } catch (e: Exception) {
                _messages.emit(e.friendly())
            }
        }
    }

    fun toggleClip(ask: Ask) {
        val path = ask.clipUrl ?: return
        clips.toggle(ask.id, api.clipUrl(path), api.authHeaders())
    }

    override fun onCleared() {
        clips.release()
    }
}

fun Throwable.friendly(): String = when (this) {
    is ClockException -> when (code) {
        "unauthorized" -> "The clock rejected the API token. Check Settings."
        "lan_only" -> "The clock only answers on the home network."
        "blocked" -> "That one isn't allowed on this clock."
        "busy" -> message.ifBlank { "The clock is busy right now." }
        "not_found" -> message.ifBlank { "Couldn't find that." }
        "unavailable" -> message.ifBlank { "That isn't available on the clock right now." }
        else -> message
    }
    else -> message ?: "Something went wrong."
}
