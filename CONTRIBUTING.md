# Contributing

Thanks for looking. This started as one person's project for one child, so the bar is simple: keep
it working on a 1 GB, four-core A35 clock, keep it safe for small children, and keep secrets and
personal data out of the repository.

## Before you open a pull request

- `python3 -m py_compile clock/*.py tools/*.py`
- `for f in clock/*.sh tools/*.sh; do sh -n "$f"; done`
- If you changed the UI or canvas, run `tools/render_screenshots.py` and look at the result.
- If you have a clock, deploy with `clock/deploy.sh` and say in the PR what you tested on it. If
  you do not, say that too; it is fine.
- Never commit `clock/config.json`, `clock/deploy.conf`, recordings, transcripts, model files or
  anything with a real name, address or key in it. Ask logs and wake word dumps are recordings
  of someone's home.

## Style

- Python 3 with the standard library, numpy, Pillow, onnxruntime, aiohttp and edge-tts. Ask before
  adding a dependency; every package has to fit on the clock.
- Shell scripts are busybox `sh`, not bash, except `clock/deploy.sh`, which runs on your computer.
- Nothing may block the audio loop in `assistant.py`. Slow work goes on a thread.
- Comments explain why, with numbers where there are numbers (milliseconds, dB, percent).
- Docs are plain English. Short sentences are fine.

## Where help is most useful

See [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md). Install reports from other clocks, permissively
licensed wake word models, and an Android build check are near the top.

## Device reports

If you got this running (or not) on your own clock, open a "Device report" issue. Knowing which
steps worked on a second device is worth a lot.
