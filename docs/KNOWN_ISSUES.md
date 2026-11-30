# Known issues

Each entry is written so it can be filed as a GitHub issue as is: the heading is the title, the
text is the body, and the last line lists the labels. They come from the original project's task
list and from limits that are visible in the code.

---

## Install steps after the Alpine base are partly reconstructed

`docs/INSTALL.md` gives the `/data` format, packages, binaries and inittab changes from the
original session's command log, but they were run over several sessions and never start to finish
on a fresh clock. How `onnxruntime` got onto the original clock is not recorded. Someone needs to
follow INSTALL.md on a freshly flashed clock and fix what is missing.

Labels: `documentation`, `help wanted`, `install`

## No wake word models ship with the repository

The openWakeWord feature models carry a non-commercial license on their pre-trained files, and the
original keyword classifiers cannot be shared. A fresh install falls back to Whisper text matching,
which is slower and uses more STT quota. Wanted: permissively licensed feature models, or a
documented, reproducible way to train "hey strawberry", "stop" and "strawberry" classifiers.

Labels: `wake-word`, `help wanted`, `licensing`

## No exporter for models/melspectrogram.npz

`wakeword.py` can use a numpy FFT instead of the ONNX melspectrogram (about 5 ms saved per 160 ms
of audio) if `models/melspectrogram.npz` exists, but the script that produced it was not kept.
Write `tools/export_mel_npz.py` that pulls `win`, `melW` and `lo` out of `melspectrogram.onnx`.
The loader already checks the result against the ONNX model.

Labels: `wake-word`, `performance`, `good first issue`

## Wake word misses over the clock's own music

With music playing about 10 dB above speech, roughly 17% of wake words were missed in testing.
The software echo canceller (`ref_aec_enabled`) helps but does not close the gap.

Labels: `wake-word`, `audio`

## Idle wake gate drops a few real wake words

The silence gate (`wake_gate_min_rms`) skipped about 4 of 149 real wake words in one test. It is
off by default for that reason. A better gate would save CPU without losing hits.

Labels: `wake-word`, `performance`

## "Stop" fires falsely, and misses at high volume

The stop keyword occasionally triggers on speech that is not "stop", and at high playback volume
it can miss a real "stop". `stop_rescue` sends borderline scores to Whisper as a check, which
costs latency.

Labels: `wake-word`, `audio`

## Fallback voices are not fed to the echo canceller

Edge TTS audio goes through the reference tap that `aec.py` uses. The Orpheus and Piper fallback
voices do not in every path, so the clock hears more of itself when it falls back.

Labels: `audio`, `bug`

## Asking a question during a video ends the video

Waking the clock while a video plays stops the video instead of pausing it and resuming after the
answer.

Labels: `media`, `enhancement`

## First video request takes 5 to 6 seconds

yt-dlp has to search and resolve the video before anything shows. `video_prewarm` helps for likely
requests only.

Labels: `media`, `performance`

## Asking for the same video again plays the same episode

A repeat request resolves to the same top result. It should prefer something not played recently.

Labels: `media`, `enhancement`

## Videos are capped at 15 minutes

`video_max_minutes` defaults to 15 and longer episodes are refused rather than played with a stop
point. Decide whether to keep the hard cap or play and stop at the limit.

Labels: `media`, `question`

## Open video search has limits

Open search runs with YouTube Restricted Mode and the checks in `media.py`, but no filter is
perfect. Document the limits plainly and consider an allowlist-only default.

Labels: `media`, `safety`

## Picture search sometimes shows the wrong subject

Asking for a well-known character can return an unrelated Openverse image. The relevance check
in `media.py` should be stricter, or prefer the Wikipedia page image for named characters.

Labels: `media`, `bug`

## Picture fallback to drawing takes 10 to 14 seconds

When no usable picture is found, the clock draws one with the Cloudflare worker. That is slow
enough that a child asks again. Show something sooner or say that it is drawing.

Labels: `media`, `performance`

## Bedtime can announce a playlist when nothing plays

If the bedtime playlist fails to resolve, the clock has already said "Playing your bedtime
playlist". Speak after playback starts, or say something else on failure.

Labels: `bug`, `audio`

## Edge TTS warm socket goes stale

The pre-opened websocket in `edgewarm.py` can be dead by the time it is used. The fallback to a
fresh connection works but adds about half a second.

Labels: `audio`, `performance`

## Groq free tier daily limit for Whisper

On a busy day the Groq Whisper quota runs out and STT moves to the Cloudflare worker, if one is
configured. Without the worker the clock stops understanding speech until the quota resets.

Labels: `stt`, `documentation`

## Simple commands still go to the LLM

Many short commands ("louder", "what time is it", "play the bedtime songs") could be answered
by local rules. More fast paths would cut latency and API use.

Labels: `enhancement`, `performance`

## UI does not reach a steady 25 FPS

On the MT8167S the face animation dips below 25 FPS during some effects. PIL drawing on four
A35 cores is the limit.

Labels: `ui`, `performance`

## Canvas ABC page renders slowly and some icons are missing

The alphabet page takes 37 to 46 ms to render, and some letters have no picture icon.

Labels: `ui`, `canvas`

## sv.sh does not notice tracebacks in worker threads

A Python exception in a background thread is printed but does not crash the process, so sv.sh
sees a healthy heartbeat while a feature is dead. Heartbeats per subsystem, or a log watcher,
would catch it.

Labels: `supervisor`, `bug`

## An interrupted deploy can leave staging files behind

If the connection drops at the wrong moment, `/data/strawberry/staging/STAMP/` can be left on the
clock. `release.sh` should clean up stale staging folders.

Labels: `deploy`, `bug`

## Wi-Fi stalls on 2.4 GHz and netwatch repairs are mostly untested

On 2.4 GHz the clock's Wi-Fi stalls and drops in busy or distant spots. netwatch.sh's repair steps
were exercised only by its self-test, not by real outages.

Labels: `network`, `help wanted`

## DHCP address changes break the app and deploys

The clock gets a new address from the router now and then. `strawberry.local` (mdns.py) covers
most cases; a DHCP reservation covers the rest. Document both in the app's setup screen.

Labels: `network`, `documentation`

## Wikipedia User-Agent has no contact address

`weblookup.py` sends `StrawberryClock/1.0` without contact details, which Wikipedia's API policy
asks for. Add a config key for it.

Labels: `good first issue`, `lookup`

## Android app has no CI and no release build

The companion app (`org.strawberryclock.app`) builds with `./gradlew assembleDebug` from a clean
checkout, with no signing keys needed. Since the rename for publication it has not been run against
a clock. There is no CI job and no release signing setup. Add a GitHub Actions job that builds the
debug APK, and test the app against a real clock.

Labels: `android`, `help wanted`

## The base system has no license

The Alpine base image and its helpers come from kortregt/lenovo-smart-clock-linux, which has no
license file at the time of writing. This project links to it and copies nothing, but packaged
images cannot be offered until that is sorted out with its author.

Labels: `licensing`, `install`
