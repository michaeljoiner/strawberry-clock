# Configuration

Everything the clock app reads lives in one file, `/data/strawberry/config.json` on the clock.
Start from `clock/config.example.json`:

```
cp clock/config.example.json clock/config.json
$EDITOR clock/config.json
clock/deploy.sh --config
```

`clock/config.json` is in `.gitignore`. It holds your API keys, so keep it out of commits.

Every key is optional. A missing key uses the default in the tables below. An empty secret
turns that provider off, and the clock falls back to the next one. With no keys at all the clock
still shows the time, runs timers and alarms, answers the touch screen, and plays music and
video (yt-dlp needs no key), but it cannot understand speech, because speech-to-text needs
either Groq or the Cloudflare STT worker.

The assistant rereads config.json on its own between conversations. ui.py and brightness.py read
it at start and on deploy.

## Who the clock talks to

| key | default | meaning |
| --- | --- | --- |
| `kid_name` | `""` | The child's first name. Used in greetings, the LLM prompt and the API. Empty means the clock never says a name. |
| `kid_age` | `4` | Age in years. Goes into the LLM prompt so answers fit the listener. |
| `assistant_name` | `"Strawberry"` | What the clock calls itself on screen and in the API. The wake word does not change with it (see [WAKEWORD.md](WAKEWORD.md)). |

## Speech, language model and pictures

| key | default | meaning |
| --- | --- | --- |
| `groq_api_key` | `""` | [Groq](https://console.groq.com) key. Used for Whisper speech-to-text, the main LLM (gpt-oss-20b, then gpt-oss-120b) and the Orpheus fallback voice. |
| `groq_json_mode` | `false` | Ask Groq for strict JSON output. Leave off unless replies come back malformed. |
| `stt_worker_url` | `""` | URL of your `strawberry-stt` Cloudflare Worker (see `cloudflare/`). Whisper on Workers AI, used when Groq is missing or over its limit. |
| `stt_worker_key` | `""` | The worker's `STT_SECRET`. |
| `llm_worker_url` | `""` | The same worker's `/llm` route. Third LLM in the chain. |
| `openrouter_api_key` | `""` | [OpenRouter](https://openrouter.ai) key. Free models, fourth in the chain. |
| `nvidia_api_key` | `""` | [NVIDIA API catalog](https://build.nvidia.com) key. Last in the chain. |
| `llm_history_messages` | `2` | How many earlier turns go with a fresh question. |
| `llm_history_followup` | `4` | The same, for a follow-up inside the follow-up window. |
| `draw_url` | `""` | URL of your `strawberry-draw` worker (FLUX.1 schnell). Empty turns drawing off. |
| `draw_secret` | `""` | The worker's `DRAW_SECRET`. |
| `draw_daily_limit` | `40` | Pictures per day before the clock says no. |
| `draw_steps` | `4` | Diffusion steps per picture. |
| `draw_timeout` | `25` | Seconds to wait for a picture. |
| `image_draw_fallback` | `true` | Draw a picture when a picture search finds nothing usable. |
| `image_seconds` | `25` | How long a picture stays on screen. |

## Voice

| key | default | meaning |
| --- | --- | --- |
| `edge_voice` | `"en-US-AvaNeural"` | Microsoft Edge online voice, the first choice. Any voice name from `edge-tts --list-voices` works. |

When Edge TTS fails, the clock tries Groq's Orpheus voice (needs `groq_api_key`) and then Piper on
the device, if it is installed at `/data/piper` (see [INSTALL.md](INSTALL.md)).

## Wake word and listening

| key | default | meaning |
| --- | --- | --- |
| `wake_words` | `["strawberry"]` | Words that count as the wake word when the clock falls back to matching Whisper text. |
| `require_wake_word` | `true` | `false` sends everything the microphone hears to speech-to-text. Only for testing. |
| `wake_model_enabled` | `true` | Use the on-device keyword models. If none load, the clock uses Whisper text matching. |
| `wake_model_dir` | `clock/models/` | Where the `.onnx` files are. |
| `wake_embedding_file` | `"embedding_model.onnx"` | Name of the shared embedding model in that folder. |
| `wake_model_file`, `stop_model_file`, `name_model_file` | `hey_strawberry.onnx`, `stop.onnx`, `name.onnx` | Classifier file per keyword: "hey strawberry", "stop", and a bare "strawberry" that is checked again with Whisper. A missing file switches that keyword off. |
| `wake_threshold`, `stop_threshold`, `name_threshold` | 0.5, 0.5, 0.95 (or the value stored in the model) | Score a keyword needs to fire. |
| `wake_threshold_music` | unset | Stricter wake threshold while music or video plays. |
| `wake_patience` | `1` | Blocks in a row above threshold before a hit. |
| `wake_refractory_seconds` | `1.5` | Quiet time after a hit. |
| `wake_threads` | `1` | onnxruntime threads for the keyword models. |
| `wake_gate_min_rms`, `wake_gate_factor`, `wake_gate_hang` | `0`, `1.5`, `1.0` | Skip scoring when the room is silent. 0 turns the gate off. |
| `wake_near_miss` | `0.0` | Log scores above this that did not fire. |
| `wake_dump_dir`, `wake_dump_max` | `""`, `300` | Save short wavs around hits and near misses here, for tuning. |
| `wake_rec_dir`, `wake_rec_max_mb` | `""`, `1500` | Record what the detector hears during playback, in 60 s wavs, for retraining. |
| `stop_rescue` | `0.5` | Score at which a "stop" heard during playback is checked again with speech-to-text. |
| `name_sleep_checks_per_hour` | `10` | Cap on how often the name model may wake a sleeping clock. |
| `sleep_wake_threshold`, `sleep_wake_patience` | `0.95`, `1` | Stricter wake settings while the clock sleeps. |
| `ref_aec_enabled` | `false` | Use the software echo canceller (`aec.py`, speexdsp) so the clock can hear "stop" over its own audio. |

## Turn timing

| key | default | meaning |
| --- | --- | --- |
| `question_start_wait_seconds` | `7.0` | How long to wait for speech after the wake word. |
| `question_start_wait_media_seconds` | `5.0` | The same while media is paused. |
| `question_pause_seconds` | `1.6` | Silence that ends a question. |
| `question_pause_dangling_seconds` | `2.4` | Longer silence allowed when the sentence sounds unfinished ("what is a..."). |
| `question_early_accept_seconds` | `0.7` | Short pause that ends a question that already looks complete. |
| `max_record_seconds` | `10.0` | Hard cap on one question. Follow-up turns use 8.0 when the key is absent. |
| `followup_window_seconds` | `0` | After an answer, listen this long without the wake word. 0 turns follow-ups off. `config.example.json` sets 6. |
| `followup_question_seconds` | `12` | Longer window when the answer ended with a question. |
| `followup_pause_seconds`, `followup_pause_dangling_seconds` | `1.3`, `2.0` | End-of-speech silence inside a follow-up. |

## Sleep and bedtime

| key | default | meaning |
| --- | --- | --- |
| `sleep_mode` | `"auto"` | `auto` sleeps during the window below, `off` never sleeps. |
| `sleep_start`, `sleep_end` | `"20:00"`, `"07:00"` | Local night window. |
| `sleep_idle_minutes` | `10` | Idle minutes inside the window before sleep. |
| `sleep_after_bedtime_minutes` | `45` | After "bedtime", sleep this many minutes later. |

## Music and video

| key | default | meaning |
| --- | --- | --- |
| `playlists` | `{}` | Named yt-dlp queries. `bedtime` is used by the bedtime command. Values are anything yt-dlp accepts: `ytsearch5:...`, a playlist URL. |
| `video_max_minutes` | `15` | Longest video allowed. |
| `video_open_search` | `true` | `true` searches all of YouTube with the safety checks in `media.py`. `false` plays only from `video_channels`. |
| `video_channels` | the list in `media.py` | Allowed channels, as `{"name", "handle", "id", "keywords", "hint"}` objects or plain `@handle` / `UC...` strings. |
| `video_prewarm` | `true` | Resolve likely videos ahead of time so they start faster. |

## Location and lookups

| key | default | meaning |
| --- | --- | --- |
| `location` | `{}` | `{"name": "Springfield", "lat": 39.8, "lon": -89.6}` for weather. With `lat` and `lon` null the clock guesses from its IP address, which sends that address to ip-api.com, ipapi.co or ipwho.is (see SECURITY.md). |

Weather comes from Open-Meteo (wttr.in as fallback), facts from Simple English Wikipedia. Neither
needs a key. `weblookup.py` sends the User-Agent `StrawberryClock/1.0`. Wikipedia asks API clients
to include contact details in the User-Agent; add yours there if you run this a lot.

## HTTP API

The `api` object, read by `api_server.py` and `asklog.py`. See [API.md](API.md).

| key | default | meaning |
| --- | --- | --- |
| `port` | `8787` | Listen port. |
| `max_age_days` | `30` | Delete asks and clips older than this. |
| `clip_cap_mb` | `200` | Delete the oldest clips above this total. |
| `min_free_mb` | `300` | Stop saving clips when `/data` has less free space. |
| `save_clips` | `true` | `false` stops saving question audio entirely. |

## Screen brightness

The `brightness` object, read by `brightness.py`.

| key | default | meaning |
| --- | --- | --- |
| `idle_dim_seconds` | `45` | No activity this long: dim. |
| `idle_dark_seconds` | `120` | And in a dark room this long: backlight off. |
| `night_dark` | `true` | Allow the backlight fully off in a dark room. |
| `dark_room_raw`, `bright_room_raw` | `4`, `8` | Light sensor raw values for dark and back to not dark. |
| `min`, `max` | `1`, `255` | Backlight range. |
| `awake_min_day`, `awake_min_night` | `150`, `40` | Floor while the clock is active, in a lit or dark room. |
| `dim_factor` | `0.35` | Idle level as a share of the ambient level. |
| `curve` | unset | Sensor to backlight points, like `"2:0 6:4 20:55 100:130 300:195 3000:255"`. Unset reads `/etc/clock/autobright.conf`. |

## Environment variables

These are for the scripts, not the app.

| variable | used by | meaning |
| --- | --- | --- |
| `STRAWBERRY_HOST` | deploy.sh | Clock address. |
| `STRAWBERRY_SSH_KEY` | deploy.sh | ssh private key. Default `~/.ssh/id_ed25519`. |
| `NETWATCH_NIGHT_FROM`, `NETWATCH_NIGHT_TO` | netwatch.sh | Hours when netwatch never reboots the clock. Default 19 and 7. |
| `SV_APP`, `SV_RUN`, `SV_LOGDIR`, `SV_INITTAB`, `SV_PY_ASSISTANT`, `SV_FAIL_WIN` | sv.sh | Paths and limits, mainly for testing sv.sh off the clock. |
| `WAKE_MODEL_DIR`, `WAKE_EMB`, `WAKE_NO_NP`, `THR` | wakeword.py | Overrides for the wake word CLI and tests. |

`clock/deploy.conf` can hold `HOST=...` and `KEY=...` lines. It is git-ignored.
