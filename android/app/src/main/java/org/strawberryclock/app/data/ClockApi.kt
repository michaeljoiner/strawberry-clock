package org.strawberryclock.app.data

/** The Strawberry companion API (clock/API.md). */
interface ClockApi {
    suspend fun health(): Health
    suspend fun status(): ClockStatus
    suspend fun play(query: String, kind: PlayKind): PlayResult
    suspend fun stop()
    suspend fun next()
    /** Returns the new volume (0-100) or null when the clock can't report it. */
    suspend fun volume(up: Boolean): Int?
    suspend fun asks(limit: Int = 50, before: String? = null): AskPage
    suspend fun deleteAsk(id: String)
    /** Pictures Strawberry drew, newest first. */
    suspend fun creations(limit: Int = 60): List<Creation>
    /** JPEG bytes for a creation. */
    suspend fun creationImage(c: Creation): ByteArray
    suspend fun deleteCreation(id: String)
    /** Absolute URL for a host-relative clip path. */
    fun clipUrl(path: String): String
    /** Headers to send when fetching clips. */
    fun authHeaders(): Map<String, String>
}
