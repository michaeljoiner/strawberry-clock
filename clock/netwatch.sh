#!/bin/sh
# netwatch.sh: the Smart Clock's Wi-Fi watchdog and persistent network log.
#
# Why: in testing, the clock's Wi-Fi stalled, then dropped, and only a power cycle brought
# it back; the kernel log died with it, so the cause is unknown. This script (a) brings Wi-Fi
# back by itself when it can and (b) keeps a log on /data that survives a reboot or a pulled
# plug, so the next drop can be diagnosed.
#
# Runs from /etc/inittab (busybox init, respawn), as plain sh: one ping every 15 s. Lives at
# /data/strawberry/netwatch.sh; everything it writes is in /data/netwatch/:
#   net.log    one "ok" line every 5 min (router ping, signal, bitrate, access point, wpa
#              state, load, free memory), a line for every slow or lost ping, and every
#              failure, action and recovery. Each line has the wall time and "up=" (seconds
#              since boot), because the clock has no RTC and restarts in 2009 until NTP answers.
#   kern.log   the kernel log with the constant chatter filtered out, appended every 5 min
#              (at once after a slow or lost ping, every check while the network is down), with a "==== first start since
#              boot" marker per boot.
#   stall_<date>_<time>.txt   the kernel's last 500 lines at a stall (or at the second failed
#              check of any other failure), with only the key dumps and non-Wi-Fi chatter
#              removed (the newest 8 are kept). net.log gets a DIAG line with every failed
#              check: assistant uptime, packet and SDIO interrupt counters, the Wi-Fi chip's
#              own counters; and a PROBE line at a stall.
#   lasttime   the last good wall time, to tell night from day after a reboot without NTP.
#   reboots    how many watchdog reboots in a row did not help (the backoff).
# net.log and kern.log are rotated by size (one old copy each: net.log.1, kern.log.1).
#
# What it does when the router stops answering (3 pings, and 1.1.1.1 does not answer either):
#   at once       only for a stall (the link looks whole: interface up, associated, address
#                 held, but nothing comes back;): leave the network and join it again,
#                 which takes 2 s. If the router answers after that, nothing else is done.
#   after 10 s    step 1: bring the interface up if it is down, make sure wpa_supplicant and
#                 udhcpc run, reassociate, renew the DHCP lease
#   30 s later    step 2: interface down/up, reconnect, a fresh DHCP lease
#   35 s later    step 3: restart wpa_supplicant and udhcpc (the same commands as /etc/clock/rcS)
#   then          steps 2 and 3 in turn, once a minute
#   last resort   reboot, after 10 min of no network (20, 40, 80... min after each reboot that
#                 did not help, at most 4 h; cleared after 10 healthy minutes). Never while
#                 sound is playing or the assistant shows a video or plays music, never at
#                 night (19:00-07:00 or the assistant's bedtime), never when the time of day
#                 is unknown, and 6 times later when other networks are in range but the home
#                 one is not (the router is off; a reboot would not help).
# A router that answers pings is "fine" whatever the internet does: an ISP outage never
# triggers anything.
#
# Switches (files in /data/netwatch/): "disabled" = log only, take no action; "noreboot" =
# never reboot; "conf" = shell variables that override the settings below.
# By hand:  netwatch.sh status   one status line, no changes
#           netwatch.sh why      would it reboot now, and if not, why not

IF=wlan0
DIR=/data/netwatch
LOG=$DIR/net.log
KLOG=$DIR/kern.log
WPA_CONF=/etc/wpa_supplicant/wpa_supplicant.conf
DHCP_PID=/run/udhcpc.$IF.pid
STATE=/run/strawberry/state.json
PIDF=/run/netwatch.pid

INTERVAL=15          # s between checks while the network is fine
FAIL_INTERVAL=10     # s between checks while it is down
STATUS_EVERY=300     # s between "ok" lines in net.log
KERN_EVERY=300       # s between kernel log saves while the network is fine
BOOT_GRACE=90        # s after boot before the first check (rcS brings Wi-Fi up by itself)
SLOW_MS=300          # a router ping slower than this gets its own log line
INET_HOST=1.1.1.1    # second opinion when the router does not answer; "" = none
REBOOT_AFTER=600     # s without network before the first reboot; doubles after each one
REBOOT_MAX=14400
NIGHT_FROM=${NETWATCH_NIGHT_FROM:-19}        # no reboot from this hour...
NIGHT_TO=${NETWATCH_NIGHT_TO:-7}           # ...until this hour
LOG_MAX_KB=512
KLOG_MAX_KB=1024
# Kernel lines that repeat all day and say nothing about a fault, and the driver's dump of
# the Wi-Fi session keys at every association, which must not be kept on disk.
KNOISE='Key Material|DUMP8 ADDRESS|\[wlan\]\(ffffff|WDK\]: kick|usb_state<|sgm37603a_led|mtk-afe-pcm|Hang_Detect|Dump cpuinfo|mtk_net\] prefix|nicRxProcessEventPacket|wlanSendSetQueryCmd|nicTxCmd:|kalEnqueueCommand|wlanGetSpeIdx|nicUpdateLinkQuality|kalQoSFrameClassif|kalIPv.FrameClassif|wlanoidQueryStaStatistics|mtk_cfg80211_get_station|rlmRecIeInfoForCl|rlmFillSyncCmdPar|T_D\[000000\] T_F\[000000\]|Status\[0\]|\|\|BW\[|\|\|AMPDU\['

# For the stall files (see stall_dump): the key dumps again, and chatter that is never about Wi-Fi.
KSECRET='Key Material|DUMP8 ADDRESS|\[wlan\]\(ffffff'
KCHATTER='sgm37603a_led|WDK\]: kick|usb_state<|Hang_Detect|mtk-afe-pcm|Dump cpuinfo|set_static_.pu_power_limit'
ASSISTANT='^/data/venv/bin/python3 /data/strawberry/assistant.py'
STALL_KEEP=8         # stall_*.txt files kept
PROBE=1              # at a stall, measure whether the router still sends (see rxprobe)

mkdir -p $DIR
[ -f $DIR/conf ] && . $DIR/conf

uptime_s() { read U _ < /proc/uptime; U=${U%%.*}; }
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') up=$U $*" >> $LOG; }
rot() { [ -f "$1" ] && [ "$(wc -c < "$1")" -gt $(($2 * 1024)) ] && mv -f "$1" "$1.1"; }
# Each check is two processes (ping and sleep): the rest is done inside the shell.
ping1() {     # sets PMS to the reply time in ms, or to nothing when no reply came
	PMS=$(ping -c 1 -W 2 "$1" 2>/dev/null)
	case "$PMS" in
		*time=*) PMS=${PMS#*time=}; PMS=${PMS%% *} ;;
		*) PMS= ;;
	esac
}
gateway() {   # sets GW to the default router on $IF (read from /proc/net/route, hex, reversed)
	GW=
	while read ifc dst g rest; do
		if [ "$ifc" = "$IF" ] && [ "$dst" = 00000000 ] && [ "$g" != 00000000 ]; then
			b4=${g#??????}; g=${g%??}; b3=${g#????}; g=${g%??}; b2=${g#??}; b1=${g%??}
			GW=$((0x$b4)).$((0x$b3)).$((0x$b2)).$((0x$b1))
			break
		fi
	done < /proc/net/route
}

# Is the network there? 0 = yes. Sets GW, MS (router ping in ms, or LOST) and NOTE.
check() {
	gateway
	MS=; NOTE=
	if [ -z "$GW" ]; then
		MS=LOST; NOTE=no-route
		return 1
	fi
	ping1 "$GW"
	if [ -z "$PMS" ] && [ "$BAD" -eq 0 ]; then     # one lost ping is not a failure: try twice more
		sleep 1; ping1 "$GW"
		[ -z "$PMS" ] && { sleep 1; ping1 "$GW"; }
		[ -n "$PMS" ] && NOTE=lossy
	fi
	MS=$PMS
	[ -n "$MS" ] && return 0
	MS=LOST
	inet_ok && { NOTE=router-silent-internet-ok; return 0; }
	return 1
}

inet_ok() { [ -n "$INET_HOST" ] && ping1 $INET_HOST && [ -n "$PMS" ]; }

# One line with everything worth knowing about the link.
status_line() {
	set -- "$1" $(iw dev $IF link 2>/dev/null | awk '/^Connected to/{b=$3} /signal:/{s=$2} /tx bitrate:/{r=$3} /freq:/{f=$2}
		END{print (b?b:"-"), (s?s:"-"), (r?r:"-"), (f?f:"-")}')
	WPA=$(timeout 5 wpa_cli -i $IF status 2>/dev/null | sed -n 's/^wpa_state=//p')
	IP=$(ip -4 addr show $IF 2>/dev/null | awk '/inet /{print $2; exit}')
	OPER=missing; [ -r /sys/class/net/$IF/operstate ] && read OPER < /sys/class/net/$IF/operstate
	read LOAD _ < /proc/loadavg
	AVAIL=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
	echo "$1 router=${MS:--}${MS_UNIT} sig=${3:--} rate=${4:--} freq=${5:--} ap=${2:--} wpa=${WPA:--} if=$OPER ip=${IP:--} load=$LOAD avail=${AVAIL}M${INET:+ inet=$INET}${NOTE:+ note=$NOTE}"
}

# What a stall looks like from the inside. The first stalls seen
# in testing looked as if an assistant restart set them off (it did not: see stalled below),
# and the kernel log showed the router acknowledging the clock's frames, and broadcasts still
# arriving, while nothing addressed to the clock came back. So every logged failed check gets
# a DIAG line: how long the assistant has been running, the interface's packet counters, the
# SDIO interrupt counts and the chip's own counters (two DIAG lines show what still moves).
asst_age() {     # sets AGE to the assistant's running time in s, or "-"
	AGE=-
	set -- $(pgrep -f "$ASSISTANT" 2>/dev/null)
	[ -n "$1" ] && [ -r /proc/$1/stat ] || return 0
	read -r S < /proc/$1/stat
	set -- ${S##*) }                 # after "pid (name) ": ${20} is the start time in 1/100 s since boot
	AGE=$((U - ${20} / 100))
}

diag() {
	asst_age
	C=
	for f in rx_packets tx_packets rx_dropped tx_errors tx_dropped; do
		v=-; [ -r /sys/class/net/$IF/statistics/$f ] && read v < /sys/class/net/$IF/statistics/$f
		C="$C $f=$v"
	done
	IRQ=$(awk '/sdio/{n = 0; for (i = 2; i <= NF && $i ~ /^[0-9]+$/; i++) n += $i; printf " irq_%s=%d", $NF, n}' /proc/interrupts)
	set -- $(drv_stat)
	[ -n "$1" ] && C="$C chip_rx_ok=$1 chip_rx_bad=$2 chip_tx=$3 chip_tx_fail=$4"
	log "DIAG assistant_up=${AGE}s$C$IRQ"
}

# The Wi-Fi chip's own running totals: frames received intact, received damaged, frames sent,
# failed send attempts. Prints nothing when the driver does not offer them. The driver hands
# over its whole answer (about 2 KB) whatever size the reader asked for, which crashes readers
# with a small buffer (awk and grep die with a segmentation fault): so one 16 KB read with dd.
DRV=/proc/net/wlan/driver
drv_stat() {
	[ -w $DRV ] || return 0
	echo stat > $DRV 2>/dev/null
	dd if=$DRV bs=16k count=1 2>/dev/null | awk -F= '/^RX Success/{r = $2 + 0; n++} /^RX with CRC/{c = $2 + 0}
		/^Tx Total cnt/{t = $2 + 0} /^Tx Fail Cnt/{f = $2 + 0} END{if (n) print r, c, t, f}'
}

# A stall: the link is whole (interface up, associated, a route) and still nothing
# comes back from the router. Seen several times in one day of testing, each time while a computer was
# copying files to the clock over ssh; the kernel log shows nothing at the moment it starts.
stalled() {
	[ -n "$GW" ] || return 1
	o=; [ -r /sys/class/net/$IF/operstate ] && read o < /sys/class/net/$IF/operstate
	[ "$o" = up ] || return 1
	[ "$(timeout 5 wpa_cli -i $IF status 2>/dev/null | sed -n 's/^wpa_state=//p')" = COMPLETED ]
}

# Does the router still send to the clock during a stall? The chip counts the frames it
# receives intact: 5 to 30 a second by themselves (beacons and broadcasts; the count moves in
# steps), and one more for every ping reply. So 80 pings add about 80 on a healthy link. In a
# stall no reply reaches the kernel: if the count still rises by about 80, the replies arrive
# and are thrown away inside the clock (chip or driver); if it rises no more than in the quiet
# 2 s before, the router is not sending them. Costs 5 s of the outage; PROBE=0 in the conf
# file turns it off once the question is settled.
rxprobe() {
	[ "$PROBE" = 0 ] && return 0
	a=$(drv_stat); [ -n "$a" ] || return 0
	sleep 2
	b=$(drv_stat)
	: > /run/netwatch.probe
	for k in 1 2; do
		i=0
		while [ $i -lt 40 ]; do
			{ ping -c 1 -W 1 "$GW" >/dev/null 2>&1 && echo r >> /run/netwatch.probe; } &
			i=$((i + 1))
		done
		wait
	done
	sleep 1
	c=$(drv_stat)
	set -- $a $b $c
	[ $# -eq 12 ] || return 0
	log "PROBE quiet 2 s: rx_ok+$(($5 - $1)) rx_bad+$(($6 - $2)) | 80 pings: replies=$(wc -l < /run/netwatch.probe) rx_ok+$(($9 - $5)) rx_bad+$((${10} - $6)) tx+$((${11} - $7)) tx_fail+$((${12} - $8))"
}

# The quick repair for a stall: leave the network and join it again. That is what cured every
# stall so far, and done this way it takes 2 s (measured), where "reassociate" takes 12 to 15:
# the driver ignores a connect request while it is connected, and wpa_supplicant waits 10 s
# before it gives up and disconnects first. The DHCP lease and the route stay as they are.
rejoin() {
	log "ACTION quick: the link is whole but the router is silent, leaving the network and joining it again"
	timeout 5 wpa_cli -i $IF disconnect >/dev/null 2>&1
	timeout 5 wpa_cli -i $IF reconnect >/dev/null 2>&1
	i=0
	while [ $i -lt 8 ]; do
		sleep 1
		ping1 "$GW"
		[ -n "$PMS" ] && return 0
		i=$((i + 1))
	done
	return 1
}

# The kernel's last minutes at a stall, in a file of its own because kern.log leaves out the
# very lines that showed what the second stall was: the driver's line for every ARP packet and
# whether the router acknowledged it. Only the key dumps and non-Wi-Fi chatter are removed.
stall_dump() {
	f=$DIR/stall_$(date '+%Y%m%d_%H%M%S').txt
	dmesg | grep -v -E "$KSECRET|$KCHATTER" | tail -n 500 > $f
	ls -t $DIR/stall_*.txt 2>/dev/null | tail -n +$((STALL_KEEP + 1)) | while read old; do rm -f "$old"; done
}

# Appends the kernel lines that are new since the last call. The newest timestamp seen is
# kept in /run (gone after a reboot, so a new boot starts from the top of the new log).
kern() {
	KLAST=0; [ -s /run/netwatch.klast ] && read KLAST < /run/netwatch.klast
	KLAST=$(dmesg | grep -v -E "$KNOISE" | tail -n 600 | awk -v last="$KLAST" -v out="$KLOG" \
		-v hdr="== $(date '+%Y-%m-%d %H:%M:%S') up=$U $1" '
		{ t = $0; sub(/^\[ */, "", t); t = t + 0 }
		t > last + 0 { if (!n++) print hdr >> out; print >> out; last = t }
		END { printf "%.6f\n", last }')
	echo "$KLAST" > /run/netwatch.klast
}

save_time() {
	e=$(date +%s)
	[ "$e" -gt 1700000000 ] || return
	read b < /proc/sys/kernel/random/boot_id
	echo "$e $U $b" > $DIR/lasttime.tmp && mv -f $DIR/lasttime.tmp $DIR/lasttime
}

# Hour of the day (0-23) on stdout, nothing when it cannot be known. Without NTP the system
# clock is wrong (2009), so the last saved good time plus the uptime since stands in for it.
hour_now() {
	e=$(date +%s)
	if [ "$e" -lt 1700000000 ]; then
		[ -s $DIR/lasttime ] || return
		read le lu lb < $DIR/lasttime
		read b < /proc/sys/kernel/random/boot_id
		if [ "$b" = "$lb" ]; then e=$((le + U - lu)); else e=$((le + U)); fi
	fi
	h=$(date -d "@$e" +%H 2>/dev/null) || return
	h=${h#0}
	echo "${h:-0}"
}

# Is the home network in range? home / others (networks seen, not ours: the router is off) /
# none (nothing seen, or wpa_supplicant does not answer: the radio itself is in doubt).
scan_state() {
	ssid=$(timeout 5 wpa_cli -i $IF list_networks 2>/dev/null | awk -F'\t' 'NR>1{print $2; exit}')
	timeout 5 wpa_cli -i $IF scan >/dev/null 2>&1
	sleep 6
	timeout 5 wpa_cli -i $IF scan_results 2>/dev/null | awk -F'\t' -v s="$ssid" '
		NR>1 { n++; if (s != "" && $5 == s) h = 1 }
		END { print (h ? "home" : (n ? "others" : "none")) }'
}

# The reason a reboot has to wait, nothing when it may go ahead.
reboot_blocked() {
	[ -e $DIR/noreboot ] && { echo "the noreboot file is set"; return; }
	if grep -q RUNNING /proc/asound/card*/pcm*p/sub*/status 2>/dev/null; then
		echo "sound is playing"; return
	fi
	if [ -r $STATE ]; then
		mode=$(sed -n 's/.*"mode": *"\([a-z_]*\)".*/\1/p' $STATE)
		case "$mode" in music|video) echo "the assistant is in $mode mode"; return ;; esac
		grep -q '"bedtime": *true' $STATE && { echo "bedtime"; return; }
	fi
	h=$(hour_now)
	[ -z "$h" ] && { echo "the time of day is unknown"; return; }
	if [ $NIGHT_FROM -gt $NIGHT_TO ]; then
		{ [ "$h" -ge $NIGHT_FROM ] || [ "$h" -lt $NIGHT_TO ]; } && { echo "night (hour $h)"; return; }
	else
		{ [ "$h" -ge $NIGHT_FROM ] && [ "$h" -lt $NIGHT_TO ]; } && { echo "night (hour $h)"; return; }
	fi
}

reboot_need() {     # s of failure needed before the next reboot (the backoff)
	N=0; [ -s $DIR/reboots ] && read N < $DIR/reboots
	need=$REBOOT_AFTER; i=0
	while [ $i -lt "$N" ] && [ $need -lt $REBOOT_MAX ]; do need=$((need * 2)); i=$((i + 1)); done
	[ $need -gt $REBOOT_MAX ] && need=$REBOOT_MAX
}

maybe_reboot() {
	reboot_need
	[ $((U - T_BAD)) -lt $need ] && return
	why=$(reboot_blocked)
	if [ -z "$why" ]; then
		sc=$(scan_state)
		[ "$sc" = others ] && [ $((U - T_BAD)) -lt $((need * 6)) ] && why="other networks are in range but not the home one (router off?)"
	fi
	if [ -n "$why" ]; then
		[ $((U - LAST_HOLD)) -ge 600 ] && { log "reboot is due (down $((U - T_BAD))s) but waits: $why"; LAST_HOLD=$U; }
		return
	fi
	log "ACTION reboot: no network for $((U - T_BAD))s, scan=$sc, watchdog reboot number $((N + 1))"
	echo $((N + 1)) > $DIR/reboots
	save_time; kern "before the watchdog reboot"; sync
	reboot
	sleep 90
	reboot -f
}

load_driver() {     # wlan0 is missing altogether: load the driver the way rcS does
	log "ACTION $IF does not exist, loading the driver"
	for d in /lib/modules /lib/modules/next /lib/modules/prev; do
		[ -e $d/wlan_drv_gen4_mt7668.ko ] && insmod $d/wlan_drv_gen4_mt7668.ko 2>/dev/null && break
	done
	i=0; while [ $i -lt 20 ] && [ ! -e /sys/class/net/$IF ]; do sleep 1; i=$((i + 1)); done
}

start_wpa() { rm -f /var/run/wpa_supplicant/$IF; wpa_supplicant -B -i $IF -c $WPA_CONF >/dev/null 2>&1; }
start_dhcp() { udhcpc -b -i $IF -p $DHCP_PID >/dev/null 2>&1; }
ensure_daemons() {
	pidof wpa_supplicant >/dev/null || { log "ACTION wpa_supplicant was not running, starting it"; start_wpa; sleep 3; }
	pidof udhcpc >/dev/null || { log "ACTION udhcpc was not running, starting it"; start_dhcp; }
}
dhcp_sig() { [ -s $DHCP_PID ] && kill -$1 "$(cat $DHCP_PID)" 2>/dev/null; }

step1() {
	log "ACTION step 1: reassociate and renew the DHCP lease"
	[ -e /sys/class/net/$IF ] || load_driver
	F=0x1; [ -r /sys/class/net/$IF/flags ] && read F < /sys/class/net/$IF/flags
	[ $(($F & 1)) -eq 0 ] && { log "ACTION $IF was down, bringing it up"; ifconfig $IF up; sleep 1; }
	ensure_daemons
	timeout 5 wpa_cli -i $IF reassociate >/dev/null 2>&1
	sleep 5
	dhcp_sig USR1
}

step2() {
	log "ACTION step 2: interface down/up, reconnect, fresh DHCP lease"
	ifconfig $IF down; sleep 2; ifconfig $IF up; sleep 2
	ensure_daemons
	timeout 5 wpa_cli -i $IF reconnect >/dev/null 2>&1
	timeout 5 wpa_cli -i $IF reassociate >/dev/null 2>&1
	sleep 6
	dhcp_sig USR2; sleep 1; dhcp_sig USR1      # release, then start again from discover
}

step3() {
	log "ACTION step 3: restart wpa_supplicant and udhcpc"
	[ -e /sys/class/net/$IF ] || load_driver
	dhcp_sig TERM; killall wpa_supplicant 2>/dev/null
	sleep 2
	killall -9 wpa_supplicant udhcpc 2>/dev/null
	ifconfig $IF down; sleep 1; ifconfig $IF up; sleep 1
	start_wpa
	sleep 6
	start_dhcp
}

act() {
	[ -e $DIR/disabled ] && return
	[ $U -lt $NEXT ] && return
	[ $STAGE -ge 3 ] && maybe_reboot      # steps 1-3 are done and it is still down
	STAGE=$((STAGE + 1))
	case $STAGE in
		1) step1; gap=30 ;;
		2) step2; gap=35 ;;
		*) if [ $((STAGE % 2)) -eq 1 ]; then step3; else step2; fi; gap=60 ;;
	esac
	uptime_s
	NEXT=$((U + gap))
}

# For a self-test harness: ". netwatch.sh" with NETWATCH_LIB set stops here,
# with the functions defined and nothing started.
[ -n "$NETWATCH_LIB" ] && return 0

uptime_s
BAD=0; MS_UNIT=
case "$1" in
	status)
		check; r=$?
		[ "$MS" != LOST ] && MS_UNIT=ms
		INET=lost; inet_ok && INET=ok
		[ $r -eq 0 ] && status_line ok || status_line FAIL
		exit $r ;;
	why)
		reboot_need
		echo "failure needed before a reboot: ${need}s (watchdog reboots in a row so far: $N)"
		echo "hour now: $(hour_now)   night is ${NIGHT_FROM}:00-${NIGHT_TO}:00"
		w=$(reboot_blocked)
		echo "a reboot would ${w:+wait: }${w:-be allowed}"
		echo "scan: $(scan_state)"
		exit 0 ;;
esac

# One copy only. A second one (started by hand) waits and leaves.
if [ -s $PIDF ] && read p < $PIDF && [ "$p" != "$$" ] && grep -q netwatch "/proc/$p/cmdline" 2>/dev/null; then
	echo "netwatch already runs (pid $p)"
	sleep 30
	exit 0
fi
echo $$ > $PIDF
exec >> $DIR/err.log 2>&1

if [ ! -e /run/netwatch.seen ]; then      # /run is a tmpfs: first start since boot
	: > /run/netwatch.seen
	echo "==== first start since boot, $(date '+%Y-%m-%d %H:%M:%S') up=$U" >> $LOG
	echo "==== first start since boot, $(date '+%Y-%m-%d %H:%M:%S') up=$U" >> $KLOG
	[ -s $DIR/reboots ] && log "this boot follows watchdog reboot number $(cat $DIR/reboots)"
fi
log "START pid=$$"

if ! grep -q '^network=' $WPA_CONF 2>/dev/null; then
	log "no Wi-Fi network is configured: nothing to watch"
	while :; do sleep 3600; done
fi
while [ $U -lt $BOOT_GRACE ]; do sleep 5; uptime_s; done

STAGE=0; NEXT=0; T_BAD=0; QUICK=; DUMPED=; LAST_STATUS=-$STATUS_EVERY; LAST_KERN=-$KERN_EVERY; LAST_NOTE=-60; LAST_HOLD=-600; OK_SINCE=$U
while :; do
	uptime_s
	if check; then
		MS_UNIT=ms; [ "$MS" = LOST ] && MS_UNIT=
		if [ $BAD -gt 0 ]; then
			la="stage $STAGE"; [ $STAGE -eq 0 ] && [ -n "$QUICK" ] && la="quick rejoin"
			log "RECOVERED after $((U - T_BAD))s (last action: $la)"
			kern "recovered"
			BAD=0; STAGE=0; QUICK=; OK_SINCE=$U; LAST_STATUS=-$STATUS_EVERY
		fi
		if [ -s $DIR/reboots ] && [ $((U - OK_SINCE)) -ge 600 ]; then
			rm -f $DIR/reboots
			log "network fine for 10 min: reboot backoff cleared"
		fi
		slow=; [ "$MS" != LOST ] && [ "${MS%%.*}" -ge $SLOW_MS ] && slow=1
		if [ $((U - LAST_STATUS)) -ge $STATUS_EVERY ]; then
			INET=; [ -n "$INET_HOST" ] && { INET=lost; inet_ok && INET=ok; }
			log "$(status_line ok)"
			INET=
			LAST_STATUS=$U
			save_time
			rot $LOG $LOG_MAX_KB; rot $KLOG $KLOG_MAX_KB; rot $DIR/err.log 256
		elif { [ -n "$NOTE" ] || [ -n "$slow" ]; } && [ $((U - LAST_NOTE)) -ge 60 ]; then
			[ -n "$slow" ] && NOTE="${NOTE:+$NOTE,}slow"
			log "$(status_line ok)"
			LAST_NOTE=$U
			kern "$NOTE"; LAST_KERN=$U
		fi
		if [ $((U - LAST_KERN)) -ge $KERN_EVERY ]; then kern; LAST_KERN=$U; fi
		sleep $INTERVAL
	else
		MS_UNIT=
		BAD=$((BAD + 1))
		if [ $BAD -eq 1 ]; then T_BAD=$U; STAGE=0; NEXT=$((U + 10)); QUICK=; DUMPED=; save_time; fi
		# every check at first, then every 12th, so a long outage cannot push the hours
		# before it out of the log
		if [ $BAD -le 12 ] || [ $((BAD % 12)) -eq 0 ]; then
			log "$(status_line "FAIL n=$BAD down=$((U - T_BAD))s")"
			diag
		fi
		kern "network down, check $BAD"
		if [ $BAD -eq 1 ] && [ ! -e $DIR/disabled ] && stalled; then
			stall_dump; DUMPED=1         # before the repair adds its own lines
			rxprobe
			QUICK=1
			rejoin
			continue                     # check again at once; still down = the steps below
		fi
		[ $BAD -eq 2 ] && [ -z "$DUMPED" ] && stall_dump
		act
		sleep $FAIL_INTERVAL
	fi
done
