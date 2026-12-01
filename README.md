# Strawberry Clock

A voice assistant for young children that runs on a Lenovo Smart Clock (first generation) after
the clock has been unlocked and moved to Alpine Linux. It shows an animated strawberry face, sets
timers and alarms, answers questions in words a four-year-old understands, plays music and short
videos from YouTube with safety checks, shows and draws pictures, and lets a parent see what was
asked from a companion Android app.

It was built for one child on one clock. It is shared because the hardware is cheap and
abandoned, and the work to make it useful might help someone else. Expect rough edges; read
[KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md).

**Not affiliated with, endorsed by or supported by Lenovo.** "Lenovo" and "Lenovo Smart Clock"
are trademarks of Lenovo. Replacing the clock's software voids whatever is left of its warranty
and can brick it.

![Idle face](docs/images/ui_idle_day.png)

| | |
| --- | --- |
| ![Listening](docs/images/ui_listening.png) | ![Timer](docs/images/ui_timer.png) |
| ![Speaking](docs/images/ui_speaking.png) | ![Night](docs/images/ui_idle_night.png) |

Pictures drawn on the device for common requests, with no network call:

![Canvas templates](docs/images/canvas_contact_sheet.png)

All screenshots are rendered offline by `tools/render_screenshots.py` from the same code that
runs on the clock.

## Features

- Wake word on the device ("hey strawberry"), with "stop" during music and video. Falls back to
  speech-to-text matching when no keyword model is installed.
- Speech-to-text with Groq Whisper or your own Cloudflare Worker.
- Answers from a chain of LLM providers (Groq, Workers AI, OpenRouter free models, NVIDIA), each
  optional, with a prompt that keeps answers short and age-appropriate.
- Weather, facts from Simple English Wikipedia, and quick answers, all without API keys.
- Timers and alarms with a countdown ring, understood without an LLM for common phrasings.
- Music and video through yt-dlp, with a blocklist, YouTube Restricted Mode, length limits,
  an optional channel allowlist, and no autoplay.
- Pictures from Openverse (CC licensed, mature content off), Wikipedia, or drawn with FLUX.1
  schnell on your own Cloudflare Worker, plus instant on-device drawings for letters, numbers,
  colors, shapes and counting.
- Bedtime mode with a playlist and a quiet night schedule.
- Automatic brightness from the light sensor, dark at night.
- A small HTTP API on the LAN and an Android companion app: status, play, stop, volume, the ask
  log with the audio of each question, and a gallery of drawings.
- Safe deploys over Wi-Fi with checks, health watching and automatic rollback, a process
  supervisor with crash reports, and a Wi-Fi watchdog.

## Hardware

| | |
| --- | --- |
| Device | Lenovo Smart Clock, first generation, 4 inch (CD-24501F) |
| SoC | MediaTek MT8167S, 4x Cortex-A35 |
| RAM | about 1 GB |
| Screen | 800x480 touch, drawn directly to `/dev/fb0` |
| Audio | two microphones, one speaker |
| OS | Alpine Linux 3.24 (aarch64) on a 4.4 kernel, from [kortregt/lenovo-smart-clock-linux](https://github.com/kortregt/lenovo-smart-clock-linux) |

The Smart Clock 2 and the Smart Clock Essential are different hardware and are not supported.

## Limitations

- Getting Alpine onto the clock means unlocking the bootloader with BROM access. See
  [INSTALL.md](docs/INSTALL.md). Parts of the install are marked unverified.
- Most features need internet and at least one API key. Offline, the clock keeps time, runs
  timers and can speak with Piper if installed.
- No wake word models are included, for licensing reasons. See [WAKEWORD.md](docs/WAKEWORD.md).
- The safety checks reduce risk; they do not remove it. Supervise.
- English only.
- Tested on exactly one clock.

## Layout

```
clock/        the app that runs on the clock (Python 3, busybox sh)
cloudflare/   optional Workers for speech-to-text, a text model and drawing
android/      companion app (Kotlin, Jetpack Compose)
docs/         install, config, deploy, API, architecture, troubleshooting, known issues
tools/        model download and screenshot rendering
```

## Getting started

1. Put Alpine on the clock: [docs/INSTALL.md](docs/INSTALL.md).
2. Configure: `cp clock/config.example.json clock/config.json`, then [docs/CONFIG.md](docs/CONFIG.md).
3. Deploy: `clock/deploy.sh --host <clock-ip> --config`, then [docs/DEPLOY.md](docs/DEPLOY.md).

More: [ARCHITECTURE.md](docs/ARCHITECTURE.md), [API.md](docs/API.md),
[TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Credits

- [kortregt/lenovo-smart-clock-linux](https://github.com/kortregt/lenovo-smart-clock-linux): the
  unlock, kernel and Alpine base this runs on. It builds on work by deadman96385 (unlock guide
  and kernel source), deletescape (AVB key and firmware) and
  [untocodes/lenovo-cube-hacking](https://github.com/untocodes/lenovo-cube-hacking). See
  [INSTALL.md](docs/INSTALL.md) for what this project added on top.
- [bkerler/mtkclient](https://github.com/bkerler/mtkclient): MediaTek BROM access for the backup.
- [openWakeWord](https://github.com/dscripka/openWakeWord): the wake word approach.
- [yt-dlp](https://github.com/yt-dlp/yt-dlp), [edge-tts](https://github.com/rany2/edge-tts),
  [Piper](https://github.com/rhasspy/piper), [Pillow](https://python-pillow.org),
  [onnxruntime](https://onnxruntime.ai), [Inter](https://rsms.me/inter/) (the font the UI uses),
  [Open-Meteo](https://open-meteo.com), [Openverse](https://openverse.org) and Wikipedia.

## License

MIT, see [LICENSE](LICENSE). Third-party notices are in [NOTICE.md](NOTICE.md). Two third-party files are bundled: the Inter font in the Android
app (SIL Open Font License 1.1) and the Gradle wrapper (Apache-2.0). Everything else third-party
(yt-dlp, ffmpeg, Piper, the wake word models, the Alpine base) is downloaded by you and keeps its
own license.
