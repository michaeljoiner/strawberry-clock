package org.strawberryclock.app.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Builds "http://host:8787" from what the user typed: "strawberry.local", "host:port" or a full URL. */
fun normalizeBase(address: String): String {
    var a = address.trim().trimEnd('/')
    if (a.isEmpty()) return a
    if (!a.startsWith("http://") && !a.startsWith("https://")) a = "http://$a"
    val hostPart = a.substringAfter("://")
    if (!hostPart.contains(':')) a = "$a:8787"
    return a
}

class HttpClockApi(address: String, private val token: String) : ClockApi {
    private val host = normalizeBase(address)
    private val base = "$host/api/v1"

    private val client = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(25, TimeUnit.SECONDS) // video /play waits up to ~15 s
        .callTimeout(30, TimeUnit.SECONDS)
        .build()

    private val json = "application/json".toMediaType()

    private suspend fun call(method: String, path: String, body: JSONObject? = null, auth: Boolean = true): JSONObject =
        withContext(Dispatchers.IO) {
            val b = Request.Builder().url(base + path)
            if (auth) b.header("Authorization", "Bearer $token")
            when (method) {
                "GET" -> b.get()
                "DELETE" -> b.delete()
                else -> b.method(method, (body ?: JSONObject()).toString().toRequestBody(json))
            }
            val resp = try {
                client.newCall(b.build()).execute()
            } catch (e: IOException) {
                throw ClockException("offline", "Can't reach the clock. Is the phone on the home Wi-Fi?")
            }
            resp.use { r ->
                val text = r.body.string()
                val obj = try { JSONObject(text) } catch (_: Exception) { JSONObject() }
                if (!r.isSuccessful || obj.optBoolean("ok", true) == false) {
                    val code = obj.optString("error").ifEmpty { "http_${r.code}" }
                    val msg = obj.optString("message").ifEmpty { friendly(code, r.code) }
                    throw ClockException(code, msg, r.code)
                }
                obj
            }
        }

    private fun friendly(code: String, http: Int) = when (code) {
        "unauthorized" -> "The API token was rejected."
        else -> "The clock said no (HTTP $http)."
    }

    override suspend fun health(): Health {
        val o = call("GET", "/health", auth = false)
        return Health(o.str("name"), o.str("api"))
    }

    override suspend fun status(): ClockStatus {
        val o = call("GET", "/status")
        val np = o.optJSONObject("now_playing")?.let { NowPlaying(it.optString("kind"), it.str("title"), it.str("query")) }
        return ClockStatus(
            mode = o.optString("mode", "idle"),
            mood = o.str("mood"),
            caption = o.str("caption"),
            bedtime = o.optBoolean("bedtime"),
            nowPlaying = np,
            volume = o.intOrNull("volume"),
            kidName = o.str("kid_name"),
            assistantName = o.str("assistant_name"),
            lastAskId = o.str("last_ask_id"),
            uptimeS = o.longOrNull("uptime_s"),
        )
    }

    override suspend fun play(query: String, kind: PlayKind): PlayResult {
        val o = call("POST", "/play", JSONObject().put("query", query).put("kind", kind.wire))
        return PlayResult(o.optString("kind", kind.wire), o.optString("query", query), o.str("title"))
    }

    override suspend fun stop() { call("POST", "/stop") }
    override suspend fun next() { call("POST", "/next") }

    override suspend fun volume(up: Boolean): Int? =
        call("POST", "/volume", JSONObject().put("direction", if (up) "up" else "down")).intOrNull("volume")

    override suspend fun asks(limit: Int, before: String?): AskPage {
        val q = buildString {
            append("/asks?limit=").append(limit)
            if (before != null) append("&before=").append(before)
        }
        val o = call("GET", q)
        val arr = o.optJSONArray("asks")
        val list = buildList {
            if (arr != null) for (i in 0 until arr.length()) {
                val a = arr.getJSONObject(i)
                add(
                    Ask(
                        id = a.optString("id"),
                        ts = a.optDouble("ts", 0.0),
                        tsIso = a.str("ts_iso"),
                        source = a.optString("source", "wake"),
                        transcript = a.str("transcript"),
                        reply = a.str("reply"),
                        action = a.str("action"),
                        query = a.str("query"),
                        mood = a.str("mood"),
                        latencyMs = a.longOrNull("latency_ms"),
                        clipUrl = a.str("clip_url"),
                        clipMs = a.longOrNull("clip_ms"),
                    )
                )
            }
        }
        return AskPage(list, o.str("next_before"))
    }

    override suspend fun deleteAsk(id: String) { call("DELETE", "/asks/$id") }

    override suspend fun creations(limit: Int): List<Creation> {
        val arr = call("GET", "/creations?limit=$limit").optJSONArray("creations") ?: return emptyList()
        return (0 until arr.length()).map { i ->
            val c = arr.getJSONObject(i)
            Creation(c.optString("id"), c.optString("prompt"), c.str("asked"), c.optDouble("ts", 0.0),
                c.optString("image_url"))
        }
    }

    override suspend fun creationImage(c: Creation): ByteArray = withContext(Dispatchers.IO) {
        val req = Request.Builder().url(clipUrl(c.imageUrl)).header("Authorization", "Bearer $token").get().build()
        val resp = try {
            client.newCall(req).execute()
        } catch (e: IOException) {
            throw ClockException("offline", "Can't reach the clock. Is the phone on the home Wi-Fi?")
        }
        resp.use { r ->
            if (!r.isSuccessful) throw ClockException("http_${r.code}", "Couldn't load that picture (HTTP ${r.code}).", r.code)
            r.body.bytes()
        }
    }

    override suspend fun deleteCreation(id: String) { call("DELETE", "/creations/$id") }

    override fun clipUrl(path: String) = if (path.startsWith("http")) path else host + path
    override fun authHeaders() = mapOf("Authorization" to "Bearer $token")
}

private fun JSONObject.str(k: String): String? = if (isNull(k) || !has(k)) null else optString(k).ifEmpty { null }
private fun JSONObject.intOrNull(k: String): Int? = if (isNull(k) || !has(k)) null else optInt(k)
private fun JSONObject.longOrNull(k: String): Long? = if (isNull(k) || !has(k)) null else optLong(k)
