# Architecture

## Hardware in one paragraph

Lenovo Smart Clock, first generation. MediaTek MT8167S, four Cortex-A35 cores, about 1 GB of
RAM, 8 GB eMMC, a 4 inch 800x480 touch screen mounted in portrait and rotated in software, a
TI TLV320ADC3101 with two microphones (captured as `hw:0,1`, 32-bit, 48 kHz, stereo), a small
speaker, an LTR-578 light sensor, a mic mute switch and volume buttons. No battery-backed clock:
every boot starts in 2009 until NTP sets the date. Software decode only; there is no GPU driver
in use.

## Processes

Four long-running Python processes and two shell daemons, all started by busybox init from
`/etc/inittab`.

```
            inittab
               |
           sv.sh run X  (one per process, plus "sv.sh watch")
     ______________|_____________________________
    |                     |                      |
assistant.py            ui.py              brightness.py        mdns.py   netwatch.sh
(venv python)       (system python)      (system python)
    |  \                  ^   |                  |
    |   \ state.json -----'   '--- cmd ----.     '-- light.json --> ui.py
    |    \ mouth (lip sync) ----> ui.py    |
    |     \ timers (json)  -----> ui.py    v
    |                               assistant.py
    '-- api_server (thread, :8787)
```

All the shared files live in `/run/strawberry/` (tmpfs). Writers replace them atomically
(write `.tmp`, then rename), so a reader never sees half a file.

| file | writer | reader | content |
| --- | --- | --- | --- |
| `state.json` | assistant | ui, brightness, release.sh | mode, mood, caption, now playing, bedtime |
| `mouth` | assistant | ui | current speech level for lip sync |
| `cmd` | ui | assistant | taps: start listening, stop, dismiss an alarm |
| `timers` | assistant (timers.py) | ui | running timers and alarms with wall-clock end times |
| `light.json` | brightness | ui, assistant | room light level, day or night palette |
| `hb.NAME` | each process (heartbeat.py) | sv.sh | uptime of the last beat and the allowed silence |

## assistant.py: one turn

1. **Capture.** `arecord` reads both microphones at 48 kHz. The left channel minus a scaled right
   channel removes about 12 dB of the clock's own sound, then the audio is decimated to 16 kHz
   mono. With `ref_aec_enabled`, `aec.py` removes another 10 to 17 dB using a copy of what was
   sent to the speaker.
2. **Wake.** `wakeword.py` scores every 80 ms block on a worker thread. A hit plays a chime and
   opens the question window. Without models, voice bursts go to Whisper and the text is matched
   against `wake_words`.
3. **Record** until a pause (`question_pause_seconds`, longer when the sentence sounds unfinished).
4. **Speech to text.** Groq Whisper, or the `strawberry-stt` Cloudflare Worker.
5. **Fast paths** that need no LLM: stop, volume, timers and alarms (`timers.py`), bedtime,
   simple canvas pictures like letters, numbers and colors (`canvas.py`).
6. **LLM.** The prompt asks for a short JSON object: what to say, a mood, and an optional action
   (`play_music`, `play_video`, `show_image`, `draw`, `lookup`, `set_timer`, ...). The chain is
   Groq gpt-oss-20b, then gpt-oss-120b, then the Workers AI model behind `strawberry-stt/llm`,
   then OpenRouter free models, then NVIDIA. A provider without a key is skipped.
7. **Lookups** (`weblookup.py`): weather from Open-Meteo, facts from Simple English Wikipedia,
   DuckDuckGo instant answers. The result goes back to the LLM for a one-or-two sentence answer.
8. **Speak.** Edge TTS over a pre-opened websocket (`edgewarm.py`, connected while the clock is
   still recording, which saves about 400 ms), then Groq Orpheus, then Piper on the device.
9. **Act.** `media.py` plays music (yt-dlp to mpg123 or ffmpeg to aplay), shows a picture
   (Openverse, then Wikipedia's page image, then a drawing from `draw.py`), or plays a video to the
   framebuffer with ffmpeg. During playback the "stop" keyword is active.
10. **Log.** `asklog.py` queues the transcript, reply and a 16 kbps Opus clip of the question for
    the companion app. Retention is in `config.json` under `api`.

## Safety model for media

`media.py` holds the rules. In short: every query (the child's words and the LLM's search terms)
goes through a blocklist; pictures come from Openverse with `mature=false` and CC licenses, with
titles and tags checked too; videos need an explicit video word from the child, run with YouTube
Restricted Mode on open searches, must not be live or age limited, must be shorter than
`video_max_minutes`, and must match what was asked. One video plays, then the clock goes back to
the face. No comments, no recommendations, no autoplay. `video_open_search: false` restricts video
to the allowlisted channels. Drawings are screened by the clock and again by the worker, which
adds a fixed cartoon style prompt.

None of this is a guarantee. See [KNOWN_ISSUES.md](KNOWN_ISSUES.md) and supervise young children.

## ui.py

Draws the animated strawberry face at 25 to 30 FPS with PIL straight into `/dev/fb0`. Backgrounds
and the body are rendered once per palette; only eyes, mouth and effects change per frame. Touch
comes from `/dev/input/event1`: a tap starts listening (or stops playback, or dismisses an alarm),
a swipe in from the left or right edge cancels what is happening or dismisses a ringing alarm. The clock face, timers, "heard" bubbles and listening glow are drawn here.

## brightness.py

Replaces the base image's `autobright`. Follows the light sensor through a curve with smoothing
and hysteresis, wakes the screen quickly on any activity, dims after `idle_dim_seconds`, and turns
the backlight off in a dark room after `idle_dark_seconds`.

## Supervision and deploys

- `heartbeat.py`: each process writes its uptime and how long it may stay silent.
- `sv.sh`: runs each process, writes crash reports with the last 30 log lines, backs off after
  failures, restarts on stale heartbeats, keeps a "good set" of files that ran 10 minutes without
  a failure, and puts it back after 3 crashes in 5 minutes.
- `release.sh`: the clock's half of a deploy. Checks staged files, waits for idle, swaps them in,
  restarts only what uses them and rolls back if heartbeats do not come back healthy.
- `deploy.sh`: the computer's half. See [DEPLOY.md](DEPLOY.md).
- `netwatch.sh`: Wi-Fi watchdog with escalating repairs and a cautious reboot rule.
- `mdns.py`: answers `strawberry.local`.

## Cloudflare Workers

Optional, in `cloudflare/`. Each holds its secret as a Worker secret, so the clock carries only a
URL and a shared secret, never a Cloudflare API token.

- `strawberry-stt`: `POST /` runs Whisper large v3 turbo on Workers AI; `POST /llm` runs a text
  model. Both check `STT_SECRET`.
- `strawberry-draw`: FLUX.1 schnell on Workers AI with a fixed child-friendly style and its own
  blocklist. Checks `DRAW_SECRET`.

Deploy them with `wrangler deploy` and `wrangler secret put STT_SECRET` (or `DRAW_SECRET`) from
each folder. Set your own `account_id` in `wrangler.toml` or let wrangler pick it up from your
login.

## Android app

`android/` is a Jetpack Compose companion app that talks to the HTTP API: status, play and stop,
volume, the ask log with question audio, and a gallery of drawings. See [API.md](API.md).
