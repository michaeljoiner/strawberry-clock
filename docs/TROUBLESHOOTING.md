# Troubleshooting

Start with these two. They answer most questions.

```
clock/deploy.sh status
clock/deploy.sh ssh 'tail -n 50 /var/log/strawberry-assistant.log'
```

Logs on the clock: `/var/log/strawberry-assistant.log`, `-ui.log`, `-brightness.log`,
`-mdns.log`, `-sv.log`, and `/data/netwatch/net.log`. Crash reports with the last 30 log lines are
in `/data/strawberry/crash/`.

## The clock does not answer the wake word

- **Mic switch.** The physical mute switch on the back wins over everything. `cat /run/clock/mic`.
- **No models.** If the log says no wake model loaded, the clock is in Whisper text mode and needs
  a working STT key. See [WAKEWORD.md](WAKEWORD.md).
- **No speech-to-text.** With neither `groq_api_key` nor `stt_worker_url`, the clock hears you
  but cannot understand you. Look for `[STT]` lines in the assistant log.
- **Asleep.** Inside `sleep_start` to `sleep_end` the clock uses `sleep_wake_threshold` (0.95 by
  default). Tap the screen, or set `sleep_mode` to `off` while testing.
- **Over music.** Wake detection gets worse with the clock's own audio playing. Try
  `ref_aec_enabled: true` and a lower volume. See KNOWN_ISSUES.md.

## It hears me but answers slowly

Look at the latency in the ask log (`/api/v1/asks`, `latency_ms`). Typical numbers on the original
clock were 2 to 3 seconds from end of speech to the first word. Above that, check:

- Wi-Fi signal in `deploy.sh status`. Below -75 dBm expect stalls.
- Groq rate limits. The log shows a fallback to the next provider when Groq refuses.
- A first video request takes 5 to 6 seconds while yt-dlp resolves it.

## No sound

- `clock-volume` (from the base image) sets the level. `cat /run/clock/volume`.
- `aplay -l` should list the built-in sound card. If it lists nothing, the base image's audio
  setup did not run.
- Edge TTS needs internet. If it is down, the clock tries Groq Orpheus and then Piper; with
  neither, it stays quiet. The log says which voice failed.

## Music or video does not play

- yt-dlp breaks when YouTube changes. Update `/data/bin/yt-dlp` first.
- `video_max_minutes` refuses long videos. The clock says it could not find one.
- At bedtime and after the video cutoff hour, video requests are refused by design (`409 busy` in
  the API).

## The screen is black

- The backlight may be off on purpose: dark room, idle for `idle_dark_seconds`. Tap it.
- `tail /var/log/strawberry-ui.log`. A crash loop shows up in `sv.sh status` and in the crash folder.
- After three crashes in five minutes following a deploy, sv.sh restores the last good files and
  leaves `/data/strawberry/RECOVERED`. `deploy.sh status` shows it.

## The clock dropped off Wi-Fi

See the section in [DEPLOY.md](DEPLOY.md). Short version: wait, then power cycle, then use the USB
cable (`usb0`, the clock at 192.168.7.2).

## deploy.sh cannot find the clock

It tries `--host`, `$STRAWBERRY_HOST`, `HOST=` in `clock/deploy.conf`, `strawberry.local`, then
the address that worked last time. mDNS across some routers and VPNs does not work; use the IP.
A DHCP reservation in the router stops the address from moving.

If the clock was reflashed, delete `clock/.deploy_known_hosts` once.

## Time is wrong

There is no battery. The clock boots in 2009 and NTP sets the date once Wi-Fi is up. Timers count
on the monotonic clock and survive the jump. Alarms use the wall clock, so after a reboot
without internet they cannot ring on time.

## Reporting a problem

Use the bug template and include the clock's model, the last 50 lines of the relevant log and
`deploy.sh status`. Remove your IP addresses, Wi-Fi name and anything a child said before you
paste logs; transcripts end up in the assistant log.
