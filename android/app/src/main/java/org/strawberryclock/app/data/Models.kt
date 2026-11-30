package org.strawberryclock.app.data

enum class PlayKind(val wire: String) { MUSIC("music"), VIDEO("video") }

data class NowPlaying(val kind: String, val title: String?, val query: String?)

data class ClockStatus(
    val mode: String,
    val mood: String?,
    val caption: String?,
    val bedtime: Boolean,
    val nowPlaying: NowPlaying?,
    val volume: Int?,
    val kidName: String?,
    val assistantName: String?,
    val lastAskId: String?,
    val uptimeS: Long?,
)

data class Ask(
    val id: String,
    val ts: Double,
    val tsIso: String?,
    val source: String,
    val transcript: String?,
    val reply: String?,
    val action: String?,
    val query: String?,
    val mood: String?,
    val latencyMs: Long?,
    val clipUrl: String?,
    val clipMs: Long?,
)

data class AskPage(val asks: List<Ask>, val nextBefore: String?)

data class PlayResult(val kind: String, val query: String, val title: String?)

data class Health(val name: String?, val api: String?)

/** Error from the clock: [code] is the API's `error` field (unauthorized, busy, blocked, ...). */
class ClockException(val code: String, override val message: String, val httpStatus: Int = 0) : Exception(message)

/** A picture Strawberry drew. [prompt] is the cleaned-up drawing prompt, [asked] what he said. */
data class Creation(val id: String, val prompt: String, val asked: String?, val ts: Double, val imageUrl: String)
