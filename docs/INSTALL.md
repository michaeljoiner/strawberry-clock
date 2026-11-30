# Installing on a Lenovo Smart Clock

This takes a stock Lenovo Smart Clock (first generation, 4 inch, model CD-24501F) to a clock
running Alpine Linux and this app. It is long, it needs a USB cable and a computer, and the first
half can brick the device if it goes wrong. Make the backup.

Read the whole page before starting.

## Where this comes from

The unlock, the kernel and the Alpine system are not this project's work. They come from
**[kortregt/lenovo-smart-clock-linux](https://github.com/kortregt/lenovo-smart-clock-linux)**,
and Part 1 below is a summary of its guide. Use its docs as the source of truth.

kortregt's repository provides:

- the bootloader unlock and the verified boot (AVB) unlock for the MT8167S;
- the 4.4 arm64 kernel build with its patches, and an initramfs with a USB network gadget;
- the Alpine Linux 3.24 root filesystem for slot B, started by busybox init;
- working Wi-Fi (MT7668), the speaker amplifier, both microphones, the display and the
  backlight;
- dropbear ssh on port 22;
- the small helpers this app relies on: `autobright`, `clock-volume`, `clockkeys`,
  `/etc/clock/audio-init.sh` and `/etc/asound.conf`, plus the LVGL clock face that this app
  replaces.

kortregt's work in turn credits:

- **deadman96385**, for the XDA unlock guide and the
  [MT8167S kernel source mirror](https://github.com/deadman96385/android_kernel_lenovo_mt8167s);
- **deletescape**, for the leaked AVB key and firmware that make the verified boot unlock possible;
- **[untocodes/lenovo-cube-hacking](https://github.com/untocodes/lenovo-cube-hacking)**, for
  hardware notes and the UART pinout;
- **[bkerler/mtkclient](https://github.com/bkerler/mtkclient)** (GPL-3.0), for MediaTek boot ROM
  access and the full eMMC backup.

Also read during the research, but not used:

- **[ThomasPrior/LenovoSmartClock2](https://github.com/ThomasPrior/LenovoSmartClock2)** roots the
  *Smart Clock 2*, a different device, and keeps it on Android. Nothing from it went into this
  clock.
- **[TRusselo/lenovo-clock-ha-kiosk](https://github.com/TRusselo/lenovo-clock-ha-kiosk)** and the
  [Home Assistant forum thread](https://community.home-assistant.io/t/hack-lenovo-smart-clock-to-display-ha-lovelace-ui/200543)
  turn the first generation clock into a Home Assistant kiosk while staying on Android.

### How the original clock was done

The rooting session was run by an AI coding agent (Google Antigravity CLI) working from
kortregt's repository and guide, with a person plugging cables and holding buttons. Everything on
this page comes from that session's command log plus this project's code. Nothing about the
unlock was worked out here.

### Licenses

kortregt/lenovo-smart-clock-linux has **no license file** at the time of writing, and neither does
untocodes/lenovo-cube-hacking. Without a license, nobody else has permission to redistribute
their code. So this repository links to them and describes what they do, and copies none of their
files, scripts, patches or images. That keeps this project's MIT license clean: MIT covers only
the code written here. If you build an image from kortregt's repository, do not publish that image
or its scripts without asking the author. mtkclient (GPL-3.0) is a separate tool you download and
run; nothing from it is included either.

### What is verified and what is not

All of this was done on one clock, once. Steps marked **unverified** were never repeated on a
second device, or the exact command was not in the log and is reconstructed from the code. Device
reports are welcome (there is an issue template for them).

## Before you start

- A Lenovo Smart Clock, first generation (CD-24501F, MediaTek MT8167S). The Smart Clock 2 and
  the Smart Clock Essential are different hardware. Nothing here has been tried on them.
- A USB cable for the clock's micro-USB port, and its barrel power supply.
- A Linux or macOS computer with Python 3, `fastboot`, and about 10 GB free for the backup.
  On macOS, mtkclient needs `sudo` because the system serial driver grabs the MediaTek device.
- Docker (or a Linux machine) to build the kernel and root filesystem from kortregt's repository.
- About two hours.

## Part 1: back up, unlock, install Alpine (kortregt's guide)

These steps follow kortregt's docs, `01-unlocking.md` through `05-usb-and-alpine.md`.

1. **Check the device.** Boot it into fastboot and run `fastboot getvar all`. The clock reported
   `product: mt8167s`, `unlocked: no`, `secure: yes` and A/B slots. Plain
   `fastboot flashing unlock` was refused.
2. **Full backup with mtkclient.** Unplug the barrel power, keep USB connected, hold
   **Volume Up** and plug power back in. Keep holding about 5 seconds. The screen stays dark;
   if you see the Lenovo logo, try again. mtkclient then dumps the whole eMMC (about 7.3 GB,
   around 35 minutes at 4 MB/s) plus the boot partitions and GPT. Compressed with zstd it was
   about 700 MB. Keep it somewhere safe and record its SHA-256. This backup is the only full way
   back to stock.
3. **Build the images** with kortregt's scripts: `boot_linux.img` (the 4.4 kernel with its
   initramfs), a rescue boot image, and an ext4 Alpine root filesystem for `system_b`. The
   session pulled the stock kernel config out of `boot_a` in the backup as a starting point.
4. **Unlock.** Boot to fastboot (hold Volume Up while plugging power in, about 15 to 20 seconds)
   and run the bootloader unlock and the AVB unlock from kortregt's `01-unlocking.md`.
   Afterwards `fastboot getvar unlocked` said `yes`, `secure` said `no`, and AVB reported
   `avb-locked: 0`.
5. **Flash and test boot.** `fastboot flash system_b system_b-alpine.img`, then
   `fastboot boot boot_linux.img` to boot it once without writing the boot partition.
6. **Make it permanent.** Once Alpine is up and reachable, write the kernel image to `boot_b` and
   set slot B active, as the guide describes. Stock Android stays on slot A.

You now have Alpine Linux 3.24 (aarch64) with the root filesystem on `/dev/mmcblk0p18`, about
60 MB of RAM in use, and the USB gadget network (`usb0`, the clock at 192.168.7.2) as a way in
when Wi-Fi does not work.

## Part 2: what this project added on top

Everything from here on is this project's own setup, not kortregt's.

### 2.1 Changes baked into the root filesystem

Before building the `system_b` image, the original session added three things to the root
filesystem tree:

```
mkdir -p -m 700 rootfs/root/.ssh
cp ~/.ssh/id_ed25519.pub rootfs/root/.ssh/authorized_keys
chmod 600 rootfs/root/.ssh/authorized_keys
cp rootfs/usr/share/zoneinfo/$TZ_NAME rootfs/etc/localtime
echo "$TZ_NAME" > rootfs/etc/timezone
```

plus a `wpa_supplicant` configuration with the home Wi-Fi network. ssh itself is kortregt's
dropbear on port 22; the only change is your public key, so you log in as root with your key and
no password. **Do not publish an image built this way.** It holds your Wi-Fi password.

**Unverified:** where exactly the Wi-Fi configuration goes depends on kortregt's current build
scripts. Follow their Wi-Fi section.

### 2.2 The `/data` partition

Android's userdata partition (`/dev/mmcblk0p29`, about 5.3 GB) is unused under Alpine. The
original clock formatted it as ext4 and mounted it at `/data`. **This erases Android's user data**
(slot A still boots, as a freshly reset clock).

```
apk add e2fsprogs
mkdir -p /data
mkfs.ext4 -q -F -O ^metadata_csum,^metadata_csum_seed -L clockdata /dev/mmcblk0p29
mount /dev/mmcblk0p29 /data
echo "/dev/mmcblk0p29 /data ext4 defaults,noatime 0 2" >> /etc/fstab
```

The two `-O ^...` options turn off ext4 features the 4.4 kernel cannot mount. Check the partition
number with `cat /proc/partitions` and `blkid` before you format anything.

### 2.3 Packages

The original session ran this (the last group, `yt-dlp mpv`, was in one of two variants of the
command, and the app does not need them):

```
apk update
apk add e2fsprogs python3 py3-pip ffmpeg gcompat libstdc++ libgcc mpg123 \
        py3-numpy py3-pillow
```

The base image already brings `alsa-utils` (`arecord`, `aplay`), `curl`, `jq`, `bluez-alsa` and
`font-inter` from kortregt's build.

The code also needs `onnxruntime` for the wake word, and uses `libspeexdsp` for echo
cancellation when it is present (`apk add speexdsp`). **Unverified:** how those were installed on
the original clock. Try
`apk add py3-onnxruntime` first, and `pip install onnxruntime` in the venv below if that fails.
The log in `/var/log/strawberry-assistant.log` names any missing module.

The assistant runs in a virtualenv that can also see the apk packages:

```
python3 -m venv --system-site-packages /data/venv
/data/venv/bin/pip install edge-tts
```

ui.py, brightness.py and mdns.py run with the system `/usr/bin/python3`.

### 2.4 Binaries in `/data/bin`

```
mkdir -p /data/bin
curl -fsSL -o /data/bin/yt-dlp https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp
chmod +x /data/bin/yt-dlp
```

That is the pure Python zipapp, not the PyInstaller build; `media.py` imports yt-dlp straight from
that file. Update it when YouTube breaks it.

`/data/bin/ffmpeg` is a static aarch64 ffmpeg with libopus. The original came out of the
`mwader/static-ffmpeg:7.1.1` Docker image:

```
docker run --rm --platform linux/arm64 --entrypoint cat mwader/static-ffmpeg:7.1.1 /ffmpeg \
  | ssh root@<clock-ip> 'cat > /data/bin/ffmpeg && chmod +x /data/bin/ffmpeg'
```

The apk `ffmpeg` from 2.3 also works for playback; the static one is what the code points at.

### 2.5 Piper, the offline voice (optional)

The Piper release is built against glibc and Alpine uses musl. `gcompat` was not enough
(`__fprintf_chk` was missing), so the session copied real glibc libraries out of a Debian arm64
container:

```
mkdir -p /data/piper
curl -fL https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_aarch64.tar.gz \
  | ssh root@<clock-ip> 'tar -xzf - -C /data/piper'

docker run --rm --platform linux/arm64 debian:bookworm-slim bash -c '
  tar -chf - -C /lib/aarch64-linux-gnu \
    ld-linux-aarch64.so.1 libc.so.6 libm.so.6 libpthread.so.0 libdl.so.2 librt.so.1 \
    libstdc++.so.6 libgcc_s.so.1 libz.so.1' \
  | ssh root@<clock-ip> 'mkdir -p /data/glibc/lib && tar -xf - -C /data/glibc/lib'
```

`assistant.py` runs Piper through `/data/glibc/lib/ld-linux-aarch64.so.1` with that library path.
The voice it expects is `/data/piper/en_US-kristin-medium.onnx` (plus its `.json`) from
[rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices). Change `PIPER_MODEL` in
`assistant.py` to use another. Each voice has its own license; check it.

### 2.6 The app and `/data/strawberry`

From your computer, in this repository:

```
cp clock/config.example.json clock/config.json   # fill in, see CONFIG.md
echo 'HOST=192.168.1.50' > clock/deploy.conf      # your clock's address
clock/deploy.sh --config
```

The first deploy creates the app folder:

```
/data/strawberry/        the app: *.py, sv.sh, release.sh, netwatch.sh, config.json
/data/strawberry/models/ wake word models, if you add them (WAKEWORD.md)
/data/strawberry/asks/   question clips and the ask log for the companion app
/data/strawberry/crash/  crash reports from sv.sh
/data/strawberry/good/   the last set of files that ran 10 minutes without failing
/data/netwatch/          Wi-Fi watchdog log
/run/strawberry/         shared state between processes (tmpfs, see ARCHITECTURE.md)
```

### 2.7 inittab

The original session first turned off kortregt's clock face and its two Home Assistant pollers,
then added start lines for the face and the assistant. Run this once on the clock:

```
cp -n /etc/inittab /etc/inittab.orig
sed -i 's|^::respawn:/usr/local/bin/clockface|#&|' /etc/inittab
sed -i 's|^::respawn:/usr/local/bin/ha-poll|#&|'   /etc/inittab
sed -i 's|^::respawn:/usr/local/bin/ha-media|#&|'  /etc/inittab
cat >> /etc/inittab <<'EOF'
::respawn:/bin/sh -c "exec /usr/bin/python3 /data/strawberry/ui.py >>/var/log/strawberry-ui.log 2>&1"
::respawn:/bin/sh -c "exec /data/venv/bin/python3 /data/strawberry/assistant.py >>/var/log/strawberry-assistant.log 2>&1"
EOF
sh /data/strawberry/release.sh setup
```

The original lines waited in a loop for the `.py` file to exist and started the assistant with
the system Python; it moved to the venv later. The two lines above are the current equivalent.

`release.sh setup` swaps kortregt's `autobright` line for brightness.py, adds netwatch.sh and
mdns.py, and runs `sv.sh install`. That rewrites the ui, assistant and brightness lines to run
through the supervisor (`sv.sh run NAME`) and adds `sv.sh watch`. Both steps keep a backup of
inittab (`/etc/inittab.pre-sv`, `/etc/inittab.pre-mdns`) and reload init. `sv.sh install` refuses to
touch inittab unless it finds exactly one line for each of the three processes.

**Unverified:** this sequence was done in several sessions on the original clock and has not been
run start to finish on a fresh one.

`clock/deploy.sh status` should then show `assistant`, `ui` and `brightness` running with fresh
heartbeats.

## Part 3: wake word models

The repository ships no `.onnx` files. Without them the clock still works: it sends speech to
Whisper and listens for the words in `wake_words`, which is slower and costs more API calls.
See [WAKEWORD.md](WAKEWORD.md) to add the feature models and your own keyword models.

## Going back to stock

Set slot A active again (`fastboot set_active a`) to boot the untouched Android, which will act
like a factory reset clock if you formatted `/data`. If anything else went wrong, restore the
mtkclient backup in BROM mode. **Unverified:** neither was tested on the original clock after
Alpine was installed.
