# Deploying to the clock over Wi-Fi

The clock needs power and Wi-Fi, nothing else. Everything below runs from your computer over ssh, so
the clock can sit anywhere in the house. Run the commands from the repository root.

## Deploy

```
clock/deploy.sh                 # everything in clock/ that differs from the clock
clock/deploy.sh media.py        # only this file (any number of files)
clock/deploy.sh --dry-run       # only list what would go
clock/deploy.sh --config        # also config.json (API keys; left alone otherwise)
clock/deploy.sh --force         # don't wait for music, a video or a conversation to end
```

What it does:

1. Finds the clock (see "Address" below) and compares md5 sums. Only files that differ are sent.
2. Uploads them to `/data/strawberry/staging/STAMP/` and checks them there: md5, a Python
   compile with the interpreter that will run them, `sh -n` for shell scripts, a JSON parse for
   config.json. A file that fails is REJECTED and nothing on the clock changes.
3. Waits until the clock is idle (no music, video, picture or conversation), up to 15 minutes.
4. Keeps the files it is about to replace in `/data/strawberry/releases/STAMP/old/`, moves the
   new ones in (one rename per file) and restarts only the processes that use them:

   | file | restarted |
   | --- | --- |
   | ui.py | ui |
   | brightness.py | brightness |
   | heartbeat.py, sv.sh | assistant, ui, brightness (sv.sh: the watcher too) |
   | netwatch.sh | netwatch |
   | mdns.py | mdns |
   | config.json, release.sh | nothing (the assistant rereads config.json by itself) |
   | any other .py, models/ | assistant |

5. Watches the heartbeats written by sv.sh. All three processes running, the restarted ones
   with a new pid and a fresh heartbeat, the microphone open, no crash: when that holds for
   15 seconds in a row within 60 seconds, the last line is `PASS: ...` and the exit code is 0.
6. Otherwise the old files go back, the same processes restart, and the last line is
   `ROLLED BACK: <reason>` with exit code 1. The crash report is in `/data/strawberry/crash/`.

Steps 3 to 6 run on the clock by themselves (`release.sh apply`). If Wi-Fi drops in the middle
the clock still finishes or rolls back; `deploy.sh status` shows the result afterwards. Only a
power cut in the second of the switch can leave a mix of old and new files; status then shows
"no result" for that deploy, and sv.sh's good set covers a crash. Deploy again to finish it.

Other ways a deploy ends without changing anything: `REJECTED` (a file failed its check) and
`NOT DEPLOYED` (still busy after 15 minutes, or another deploy is running), both exit code 2.

The restart is silent. The clock says nothing when it comes back, at night too. The assistant is
deaf for about 5 seconds and the face blinks for about 2 seconds if ui.py restarts.

Don't copy single files by hand with `cat > /data/strawberry/x.py` any more: that skips the
checks, and after three crashes sv.sh puts the last good files back anyway.

## Roll back

```
clock/deploy.sh rollback          # undo the last deploy that passed
clock/deploy.sh rollback --force  # without waiting for idle
```

It puts back the files that deploy replaced, restarts what uses them and waits for the
heartbeats. Run it again to undo the deploy before that; the last 3 passed deploys are kept.

There are two more safety nets on the clock that need nobody (sv.sh):

- a process that crashes 3 times within 5 minutes after files changed gets the last good set
  back (the files that last ran 10 minutes without a failure, in `/data/strawberry/good/`). It
  leaves `/data/strawberry/RECOVERED`, which the next deploy and `status` show;
- a process that stops sending heartbeats (hang) is restarted.

## Status

```
clock/deploy.sh status
```

Shows the address, the version (the stamp of the last deploy that passed, and any files changed
outside deploy.sh since), each process with its uptime and heartbeat age, the last crash
report, the good set, a RECOVERED flag if there is one, free disk and memory, Wi-Fi signal in
dBm, and whether it is idle. Roughly: above -60 dBm is strong, below -75 dBm expect dropouts.

Other handy ones: `clock/deploy.sh log` (what the last deploy wrote), `clock/deploy.sh ssh`
(a shell on the clock), `clock/deploy.sh ssh 'tail -n 30 /var/log/strawberry-sv.log'`.

## Address

The clock gets its address from the router by DHCP, so it can change. deploy.sh tries, in order:

1. `--host NAME`
2. `$STRAWBERRY_HOST`
3. `HOST=...` in `clock/deploy.conf`
4. `strawberry.local` (answered by mdns.py on the clock)
5. the address that worked last time (`clock/.deploy_host`)
6. `DEFAULT_IP` in deploy.sh, empty by default

To make it boring, add a DHCP reservation for the clock in the router (look for "smartclock" in
the router's client list and pin it to its current address). With the reservation, the Android
app and any fixed address you typed in keep working too.

deploy.sh remembers the clock's ssh host key in `clock/.deploy_known_hosts`. If the clock is
ever reflashed, delete that file once.

## What works from across the house, and what needs the desk

Works over Wi-Fi: deploys and rollbacks, status, logs, crash reports, the HTTP API ([API.md](API.md)),
the Android app, and screen grabs of the framebuffer over ssh.

Desk only:

- Sound tests that play phrases from a computer speaker into the clock's microphone. The clock
  has to be within earshot. Otherwise test the wake word and stop word by speaking to it.
- The USB network (`usb0`, 192.168.7.2 on the clock) is a second way in when the clock is
  plugged into your computer by USB. Nothing in clock/ uses it. It is the rescue path if Wi-Fi
  settings are ever broken.
- Reflashing or anything below Alpine (boot loader, kernel): cable.

## If the clock drops off Wi-Fi

1. Wait a few minutes. netwatch.sh pings the router every 15 s. When it stops answering it
   rejoins the network, then restarts the interface, then wpa_supplicant and DHCP, in turn
   once a minute. After 10 minutes without network it reboots the clock, but never during
   music or video, never at night (19:00 to 07:00 by default, see NETWATCH_NIGHT_FROM and NETWATCH_NIGHT_TO
   in netwatch.sh, or while bedtime mode is on), and with a growing pause
   if a reboot did not help. An internet outage with the router still up triggers nothing.
2. `clock/deploy.sh status`. If it answers, read the Wi-Fi line and the last lines of
   netwatch's log: `clock/deploy.sh ssh 'tail -n 20 /data/netwatch/net.log'`.
3. If it does not answer, check that your computer is on the same Wi-Fi and that the router
   lists the clock. A new address goes in with `--host` (or set up the DHCP reservation).
4. If the face is frozen or dark, or it stays away at night when netwatch will not reboot:
   pull the power plug, wait ten seconds, plug it back in. It starts everything by itself
   (inittab, sv.sh), restores timers and alarms, and comes back idle and quiet.
5. Still not on the network after a power cycle: last resort is the USB cable at the desk
   (usb0, see above).

## Keys and ssh

deploy.sh logs in as root with `$STRAWBERRY_SSH_KEY`, else `KEY=...` from `clock/deploy.conf`,
else `~/.ssh/id_ed25519`. `clock/deploy.conf`, `clock/.deploy_host`, `clock/.deploy_known_hosts`
and `clock/config.json` are git-ignored. Keep it that way.

## Files

| on the clock | what |
| --- | --- |
| `/data/strawberry/*.py, *.sh, models/, config.json` | the running app |
| `/data/strawberry/releases/STAMP/` | per deploy: `old/` (replaced files), `log`, `RESULT`, `MANIFEST` |
| `/data/strawberry/VERSION` | stamp of the last deploy that passed |
| `/data/strawberry/good/` | last set that ran 10 minutes without a failure (sv.sh) |
| `/data/strawberry/bad/STAMP/` | files sv.sh replaced in an automatic rollback |
| `/data/strawberry/crash/` | crash and hang reports with the last 30 log lines, newest 30 kept |
| `/data/strawberry/RECOVERED` | present after an automatic rollback, until the next passed deploy |
| `/var/log/strawberry-*.log` | process logs, cut down at 4 MB (sv.sh) |
| `/etc/inittab` | starts everything (see INSTALL.md) |
