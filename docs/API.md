# Strawberry Clock API (v1, draft 0.2)

A small HTTP/JSON API that runs on the clock for the Android companion app.
LAN only, token auth, plain HTTP. Status: **draft**. Field names below are the
contract; fields marked *(may be null)* can be missing data, not missing keys.

## Connection

- Base URL: `http://<clock-ip>:8787/api/v1` (or `strawberry.local` if mDNS works on your network).
- Requests from non-private addresses are refused (`403 lan_only`). Allowed:
  `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`, `169.254.0.0/16`, IPv6 link-local/ULA.
- All bodies are JSON (`Content-Type: application/json`), UTF-8.
- Times: `ts` is Unix epoch seconds (float), `ts_iso` is local time ISO 8601 with offset.

## Auth

Every endpoint except `GET /health` needs the token:

```
Authorization: Bearer <token>
```

For audio URLs handed to a media player that can't set headers, `?token=<token>`
in the query string is also accepted.

The token is generated on the clock the first time the server starts and stored in
`/data/strawberry/api_token` (mode 600). Get it once for pairing with:
`ssh root@<clock-ip> cat /data/strawberry/api_token`. Wrong or missing token: `401 unauthorized`.

## Errors

Non-2xx responses always look like:

```json
{"ok": false, "error": "unauthorized", "message": "human readable text"}
```

`error` codes: `unauthorized` (401), `lan_only` (403), `blocked` (403, kid-safe
filter refused the request), `not_found` (404), `bad_request` (400),
`busy` (409, e.g. bedtime mode locks playback), `unavailable` (503, feature not
ready on this device), `internal` (500).

## Endpoints

### `GET /health` (no auth)

```json
{"ok": true, "name": "Strawberry", "api": 1}
```

Use it to check that a typed-in IP is a Strawberry clock.

### `GET /status`

```json
{
  "ok": true,
  "mode": "idle",                 // idle | listening | thinking | speaking | music | video | image
  "mood": "happy",                // happy | excited | sleepy | silly
  "caption": "",                  // what's on screen right now
  "bedtime": false,
  "now_playing": {                // null when nothing is playing
    "kind": "music",              // music | video
    "title": "Baby Shark Dance",  // (may be null)
    "query": "baby shark"         // what was asked for (may be null)
  },
  "volume": 60,                   // 0-100 (may be null if the device can't report it)
  "kid_name": "Sam",
  "assistant_name": "Strawberry",
  "last_ask_id": "20261123-153012-4f2a",   // newest ask log entry (may be null)
  "uptime_s": 3600
}
```

Poll every 2-5 s while the app is in the foreground. Use `last_ask_id` to know
when to refresh the ask log.

### `POST /play`

Plays YouTube Music audio or a YouTube video by search query. Goes through the
same kid-safe filters as voice requests.

Request:
```json
{"query": "baby shark", "kind": "music"}   // kind: music (default) | video
```

Response `202`:
```json
{"ok": true, "kind": "music", "query": "baby shark", "title": "Baby Shark Dance"}  // title may be null
```

Music returns at once (title is usually null; it shows up in `/status` once the song
starts). **Video waits until the video is on screen** (1-15 s) and returns its title,
so use a read timeout of at least 20 s for `kind: video`.

Refused by the filter: `403 {"ok": false, "error": "blocked", "message": "..."}`.
Video-only refusals: bedtime or past the clock's video cutoff hour → `409 busy`;
nothing kid-safe found → `404 not_found`; replaced by a newer request → `409 busy`.
If the video feature isn't installed on the clock yet: `503 unavailable`.
Playback starts asynchronously; watch `/status` for `now_playing`.

### `POST /stop`

Stops music, video and speech. Response: `{"ok": true}`.

### `POST /next`

Skips to the next music track. Response: `{"ok": true}`. Nothing playing or a video
playing: `409 busy`.

### `POST /volume`

```json
{"direction": "up"}     // up | down (5 steps)
{"level": 40}           // or an exact level 0-100
```

Response: `{"ok": true, "volume": 65}` (`volume` may be null).

### `GET /asks?limit=50&before=<id>`

The ask log, newest first. `limit` 1-200 (default 50). `before` pages backwards:
pass the `next_before` from the previous page.

```json
{
  "ok": true,
  "asks": [
    {
      "id": "20261123-153012-4f2a",
      "ts": 1795469412.3,
      "ts_iso": "2026-01-15T15:30:12+00:00",
      "source": "wake",            // wake | tap | followup | app
      "transcript": "what do sharks eat",
      "reply": "Sharks eat fish and other sea creatures!",
      "action": "lookup",          // none | play_music | stop_music | next_song | bedtime | volume_up | volume_down | lookup | show_image | play_video | ...
      "query": "Shark",            // action argument (may be empty)
      "mood": "happy",
      "latency_ms": 2900,          // end of speech -> answer ready (may be null)
      "clip_url": "/api/v1/clips/20261123-153012-4f2a.ogg",   // null if no clip (not saved, deleted, or still encoding)
      "clip_ms": 1800              // clip length (may be null)
    }
  ],
  "next_before": "20261123-152955-91bc"   // null when there are no older entries
}
```

### `GET /asks/<id>`

One entry, same shape as an element of `asks`: `{"ok": true, "ask": {...}}`.

### `DELETE /asks/<id>`

Deletes the entry and its clip. `{"ok": true}`.

### `GET /clips/<id>.ogg`

The child's question audio: Ogg Opus, mono, 16 kHz, about 16 kbps (roughly 2 KB per second).
`Content-Type: audio/ogg`. Supports `HEAD` and `Range` is not supported (clips are tiny).
`404` once retention has deleted it. Clips are encoded in the background after
the answer is spoken, so `clip_url` can be null for a few seconds on a brand-new entry.

### `GET /creations?limit=50&before=<id>`

Pictures Strawberry drew, newest first. `limit` is 1 to 200. Pass `next_before` back as `before`
for the next page; it is null on the last page.

```json
{
  "ok": true,
  "creations": [ { "...": "the picture's saved metadata", "image_url": "/api/v1/creations/20260101-120000-ab12.jpg" } ],
  "next_before": "20260101-115500-9f3c"
}
```

### `GET /creations/<id>.jpg`

The picture as `image/jpeg`. Supports `HEAD`. `404` if it is gone.

### `DELETE /creations/<id>`

Deletes one picture. `404` if there is no such picture.

### `GET /storage`

```json
{
  "ok": true,
  "asks": 412,
  "clips": 380,
  "clip_bytes": 5242880,
  "cap_bytes": 209715200,       // clips are deleted oldest-first above this
  "max_age_days": 30,           // clips and log entries older than this are deleted
  "free_bytes": 1073741824,     // free space on /data
  "saving": true                // false when free space is below the floor (clips paused)
}
```

## Retention (defaults, configurable in config.json under `"api"`)

| key | default | meaning |
| --- | --- | --- |
| `port` | 8787 | listen port |
| `max_age_days` | 30 | delete asks and clips older than this |
| `clip_cap_mb` | 200 | delete oldest clips above this total |
| `min_free_mb` | 300 | stop saving clips when /data has less free space |
| `save_clips` | true | turn clip saving off entirely |

## Notes for the app

- The clock is single-user; there's no account system beyond the token.
- Plain HTTP on the LAN: on Android, allow cleartext for the clock's IP via a network security config.
- Changes to this contract will bump the draft number at the top and be listed here.

## Changelog

- 0.2: `/volume` accepts `level`; video `/play` waits for the video and lists its refusal codes;
  `/next` is music-only; `mode` can be `image`; requests made from the app show up in the
  ask log with `source: "app"` (transcript like `(app) play baby shark`).
- 0.1: first draft.
