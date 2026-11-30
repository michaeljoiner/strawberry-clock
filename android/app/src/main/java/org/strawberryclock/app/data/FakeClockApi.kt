package org.strawberryclock.app.data

import kotlinx.coroutines.delay

/** In-memory clock for previews and offline UI work. */
class FakeClockApi : ClockApi {
    private var playing: NowPlaying? = NowPlaying("music", "Baby Shark Dance", "baby shark")
    private var vol = 60
    private val now = System.currentTimeMillis() / 1000.0

    private val log = mutableListOf(
        Ask("20261123-081502-a1b2", now - 120, null, "wake", "play baby shark", "Here's Baby Shark! Doo doo doo!",
            "play_music", "baby shark", "excited", 1840, "/api/v1/clips/20261123-081502-a1b2.ogg", 2100),
        Ask("20261123-080930-c3d4", now - 600, null, "wake", "why is the sky blue", "Sunlight bounces around in the air, and blue light bounces the most!",
            "answer", null, "curious", 2210, "/api/v1/clips/20261123-080930-c3d4.ogg", 1800),
        Ask("20261123-075811-e5f6", now - 1500, null, "tap", "show me a fire truck video", "Vroom! Here comes a fire truck video.",
            "play_video", "fire truck for kids", "happy", 3100, null, null),
        Ask("20261123-074000-0a0b", now - 2800, null, "app", null, null, "play_music", "wheels on the bus", null, null, null, null),
    )

    override suspend fun health() = Health("strawberry", "1")
    override suspend fun status(): ClockStatus {
        delay(150)
        return ClockStatus(if (playing != null) playing!!.kind else "idle", "happy", null, false, playing, vol,
            "Sam", "Strawberry", log.firstOrNull()?.id, 7200)
    }
    override suspend fun play(query: String, kind: PlayKind): PlayResult {
        delay(400)
        playing = NowPlaying(kind.wire, query.replaceFirstChar { it.uppercase() }, query)
        return PlayResult(kind.wire, query, playing!!.title)
    }
    override suspend fun stop() { playing = null }
    override suspend fun next() { playing = playing?.copy(title = "Next song") }
    override suspend fun volume(up: Boolean): Int { vol = (vol + if (up) 10 else -10).coerceIn(0, 100); return vol }
    override suspend fun asks(limit: Int, before: String?): AskPage {
        delay(200)
        return AskPage(if (before == null) log.take(limit) else emptyList(), null)
    }
    override suspend fun deleteAsk(id: String) { log.removeAll { it.id == id } }
    override suspend fun creations(limit: Int) = emptyList<Creation>()
    override suspend fun creationImage(c: Creation) = ByteArray(0)
    override suspend fun deleteCreation(id: String) {}
    override fun clipUrl(path: String) = "http://fake$path"
    override fun authHeaders() = emptyMap<String, String>()
}
