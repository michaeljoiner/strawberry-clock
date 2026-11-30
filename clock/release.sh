#!/bin/sh
# The clock's half of a deploy. clock/deploy.sh on the Mac uploads the changed files
# to /data/strawberry/staging/STAMP/ and starts this script; it also works by hand over ssh.
#
#   release.sh apply STAMP [force]  check the staged files (md5, Python compile, sh -n, JSON),
#                                   wait until the clock is idle, keep the files they replace in
#                                   releases/STAMP/old/, move the new ones in (one rename each),
#                                   restart only the processes that use them, then watch sv.sh's
#                                   heartbeats: healthy for 15 s in a row within 60 s = PASS,
#                                   else the old files go back and it says ROLLED BACK.
#   release.sh rollback [force]     undo the newest deploy that passed.
#   release.sh status               version, uptime, heartbeats, last crash, Wi-Fi, disk.
#   release.sh log [STAMP]          what the last (or that) deploy wrote.
#   release.sh setup                inittab lines for sv.sh and mdns.py. Safe to repeat.
#
# "apply" is started detached, so a Wi-Fi drop in the middle cannot leave a half-done switch: it
# finishes (or rolls back) by itself and the answer is in releases/STAMP/RESULT.
# The last 3 passed releases are kept. Plain busybox sh.

A=/data/strawberry
R=/run/strawberry
REL=$A/releases
STG=$A/staging
PROCS="assistant ui brightness"
HEALTH_MAX=60   # seconds to become healthy after the restart
STABLE=15       # ... and to stay healthy in a row
IDLE_WAIT=900   # how long to wait for music, video or talk to end before giving up

up() { read -r u _ < /proc/uptime; echo "${u%%.*}"; }
mode() { grep -o '"mode": *"[a-z_]*"' $R/state.json 2>/dev/null | cut -d'"' -f4; }
say() { echo "$(date '+%H:%M:%S') $*" >> "$D/log"; echo "$*" 2>/dev/null; }
pid_of() { cat "$R/sv/$1.pid" 2>/dev/null; }

busy() {  # why she should not be restarted right now; nothing when idle
	m=$(mode)
	case $m in
	'' | idle) ;;
	music | video | image) echo "$m is playing"; return ;;
	*) echo "she is $m"; return ;;
	esac
	pgrep -x mpg123 > /dev/null && echo "music is playing"
}

owners_of() {  # what has to restart before a new copy of this file is in use
	case $1 in
	ui.py) echo ui ;;
	brightness.py) echo brightness ;;
	heartbeat.py) echo "assistant ui brightness" ;;
	sv.sh) echo "watch assistant ui brightness" ;;  # the launchers read the new sv.sh at their next start
	netwatch.sh) echo netwatch ;;
	mdns.py) echo mdns ;;
	release.sh | config.json) ;;
	*) echo assistant ;;
	esac
}

check_files() {
	cd "$S/files" || { why="no staged files in $S"; return 1; }
	md5sum -c ../MD5 > /dev/null 2>&1 || { why="a file did not arrive intact (md5 differs)"; return 1; }
	for f in $FILES; do
		case $f in
		*.py)
			case $f in
			ui.py | brightness.py | mdns.py) pys=/usr/bin/python3 ;;
			heartbeat.py) pys="/usr/bin/python3 /data/venv/bin/python3" ;;
			*) pys=/data/venv/bin/python3 ;;
			esac
			for py in $pys; do
				err=$($py -c 'import sys
compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' "$f" 2>&1) || { why="$f does not compile: $(echo "$err" | tail -n 1)"; return 1; }
			done
			;;
		*.sh) sh -n "$f" 2> /dev/null || { why="$f has a shell syntax error"; return 1; } ;;
		config.json)
			/usr/bin/python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if isinstance(d, dict) and d else 1)' "$f" 2> /dev/null || { why="config.json is not valid JSON"; return 1; }
			;;
		esac
	done
	cd "$A" || return 1
}

wait_idle() {  # $1 = force
	[ "$1" = force ] && return 0
	t_end=$(($(up) + IDLE_WAIT)); told=""
	while b=$(busy); [ -n "$b" ]; do
		[ "$b" = "$told" ] || say "waiting until the clock is idle ($b)"
		told=$b
		[ "$(up)" -lt "$t_end" ] || { why="still busy after $((IDLE_WAIT / 60)) minutes ($b)"; return 1; }
		sleep 2
	done
}

restart() {  # $1 = list of owners
	for o in $1; do
		case $o in
		assistant | ui | brightness)
			pid=$(pid_of "$o")
			if [ -n "$pid" ] && [ -d "/proc/$pid" ]; then
				kill "$pid" 2> /dev/null  # SIGTERM: sv.sh starts it again at once, no crash report
			else  # between two starts (sv.sh waits after a crash): cut the wait short
				pkill -KILL -f "sv.sh run $o\$" 2> /dev/null || pkill -f "^/[a-z/]*python3 $A/$o.py\$" 2> /dev/null
			fi
			;;
		watch) kill "$(cat $R/sv/watch.pid 2> /dev/null)" 2> /dev/null ;;
		netwatch) kill "$(cat /run/netwatch.pid 2> /dev/null)" 2> /dev/null ;;
		mdns) pkill -f "^/usr/bin/python3 $A/mdns.py" 2> /dev/null ;;
		esac
	done
}

check_once() {  # sets $why
	now=$(up)
	for p in $PROCS; do
		for t in $(cat "$R/sv/$p.fails" 2> /dev/null); do
			[ "$t" -ge "$t0" ] && { why="$p crashed or hung after the switch"; crashed=1; return 1; }
		done
		pid=$(pid_of "$p")
		[ -n "$pid" ] && [ -d "/proc/$pid" ] || { why="$p is not running"; return 1; }
		case " $restarted " in *" $p "*)
			[ "$pid" != "$(cat "$D/pid.$p" 2> /dev/null)" ] || { why="$p has not restarted"; return 1; }
			;;
		esac
		b=""
		[ -f "$R/hb.$p" ] && read -r b _ < "$R/hb.$p"
		b=${b%%.*}
		case $b in '' | *[!0-9]*) why="$p sends no heartbeat"; return 1 ;; esac
		[ $((now - b)) -le 30 ] || { why="$p: last heartbeat $((now - b)) s ago"; return 1; }
	done
	case " $restarted " in *" assistant "*)
		[ -n "$(pgrep -P "$(pid_of assistant)" arecord)" ] || { why="the assistant has not opened the microphone"; return 1; }
		;;
	esac
	return 0
}

wait_healthy() {
	t_end=$(($(up) + HEALTH_MAX)); ok_since=""; crashed=""
	while :; do
		if check_once; then
			[ -n "$ok_since" ] || ok_since=$(up)
			[ $(($(up) - ok_since)) -ge "$STABLE" ] && return 0
		else
			[ -n "$crashed" ] && return 1
			ok_since=""
			[ "$(up)" -lt "$t_end" ] || return 1
		fi
		sleep 1
	done
}

owners_for() {  # $FILES -> $restarted (each owner once)
	restarted=""
	for f in $FILES; do
		for o in $(owners_of "$f"); do
			case " $restarted " in *" $o "*) ;; *) restarted="$restarted $o" ;; esac
		done
	done
	restarted=${restarted# }
}

begin_switch() {
	echo $(($(up) + 300)) > "$R/sv/deploy.hold"  # sv.sh leaves the rollback to us meanwhile
	for p in $PROCS; do pid_of "$p" > "$D/pid.$p"; done
	t0=$(up)
}

restore_old() {
	for f in $FILES; do
		if grep -qx "$f" "$D/NEW" 2> /dev/null; then
			rm -f "$A/$f"
		else
			cp -p "$D/old/$f" "$A/$f.rl-new" && mv -f "$A/$f.rl-new" "$A/$f"
		fi
	done
	rm -f $R/sv/*.fails
}

manifest() { (cd "$A" && md5sum $(ls *.py *.sh models/* 2> /dev/null) 2> /dev/null); }

prune() {
	[ -d "$REL" ] || return 0
	n=0; m=0
	for d in $(ls -1d "$REL"/*/ 2> /dev/null | sort -r); do
		if grep -q "^PASS" "$d/RESULT" 2> /dev/null; then
			n=$((n + 1)); [ $n -le 3 ] && continue
		else
			m=$((m + 1)); [ $m -le 3 ] && continue
		fi
		case $d in "$REL"/2*) rm -rf "$d" ;; esac
	done
	for d in "$STG"/2*/; do
		[ -d "$d" ] && [ "$d" != "$S/" ] && [ -n "$(find "$d" -maxdepth 0 -mmin +60 2> /dev/null)" ] && rm -rf "$d"
	done
}

finish() {  # RESULT line
	echo "$1" > "$D/RESULT"
	say "$1"
	rm -f "$R/sv/deploy.hold"
	rmdir "$R/deploy.lock" 2> /dev/null
	[ -n "$S" ] && case $S in "$STG"/2*) rm -rf "$S" ;; esac
	prune
}

lock() {
	mkdir -p "$R/sv"
	if ! mkdir "$R/deploy.lock" 2> /dev/null; then
		other=$(cat "$R/deploy.lock/pid" 2> /dev/null)
		if [ -n "$other" ] && [ -d "/proc/$other" ]; then
			echo "NOT DEPLOYED: another deploy is running on the clock (pid $other)"
			return 1
		fi
	fi
	echo $$ > "$R/deploy.lock/pid"
}

apply() {
	stamp=$1; force=$2
	case $stamp in 2[0-9]*) ;; *) echo "usage: release.sh apply STAMP [force]" >&2; exit 2 ;; esac
	S=$STG/$stamp; D=$REL/$stamp
	mkdir -p "$D/old/models"
	chmod 700 "$STG" "$REL" 2> /dev/null  # a staged or replaced config.json holds API keys
	trap '' HUP PIPE
	lock > "$D/RESULT.tmp" || { mv "$D/RESULT.tmp" "$D/RESULT"; cat "$D/RESULT"; exit 2; }
	rm -f "$D/RESULT.tmp"
	FILES=$(awk '{ print $2 }' "$S/MD5" 2> /dev/null)
	echo "$FILES" > "$D/FILES"
	say "deploy $stamp: $(echo $FILES)"
	[ -n "$FILES" ] || { finish "REJECTED: nothing staged"; exit 2; }
	check_files || { cd "$A"; finish "REJECTED, nothing changed on the clock: $why"; exit 2; }
	say "files arrived intact and compile"
	owners_for
	if [ -n "$restarted" ]; then
		wait_idle "$force" || { finish "NOT DEPLOYED, nothing changed on the clock: $why (use --force to restart anyway)"; exit 2; }
	fi
	begin_switch
	: > "$D/NEW"
	for f in $FILES; do
		if [ -f "$A/$f" ]; then cp -p "$A/$f" "$D/old/$f"; else echo "$f" >> "$D/NEW"; fi
	done
	mkdir -p "$A/models"
	for f in $FILES; do
		touch "$S/files/$f"  # "changed now" for sv.sh's good-set timer
		case $f in config.json) chmod 600 "$S/files/$f" ;; *.sh | *.py) chmod 755 "$S/files/$f" ;; esac
		mv -f "$S/files/$f" "$A/$f"
	done
	say "switched $(echo $FILES | wc -w) file(s) in; restarting: ${restarted:-nothing}"
	restart "$restarted"
	if wait_healthy; then
		echo "$stamp" > "$A/VERSION"
		manifest > "$D/MANIFEST"
		if [ -f "$A/RECOVERED" ]; then mkdir -p "$A/crash"; mv "$A/RECOVERED" "$A/crash/RECOVERED-$stamp.txt"; fi
		setup >> "$D/log" 2>&1
		finish "PASS: $stamp is running and healthy $(($(up) - t0)) s after the switch (restarted: ${restarted:-nothing})"
		exit 0
	fi
	reason=$why
	say "not healthy: $reason. Putting the old files back"
	last=$(find "$A/crash" -name '*.txt' -newer "$D/NEW" 2> /dev/null | sort | tail -n 1)  # written since the switch
	[ -n "$last" ] && cp -p "$last" "$D/crash.txt"
	restore_old
	sleep 1  # a failure of the rejected files that is being written right now stays before t0
	rm -f $R/sv/*.fails
	t0=$(up)
	for p in $PROCS; do pid_of "$p" > "$D/pid.$p"; done
	restart "$restarted"
	if wait_healthy; then
		finish "ROLLED BACK: $reason. The old files are back and healthy${last:+ (crash report: $last)}"
	else
		finish "ROLLED BACK BUT NOT HEALTHY: first $reason, and with the old files back: $why. sv.sh keeps trying; see release.sh status"
	fi
	exit 1
}

rollback() {
	force=$1; S=""
	D=""
	for d in $(ls -1d "$REL"/*/ 2> /dev/null | sort -r); do
		grep -q "^PASS" "$d/RESULT" 2> /dev/null && [ ! -f "$d/UNDONE" ] && { D=${d%/}; break; }
	done
	[ -n "$D" ] || { echo "nothing to roll back: no passed deploy is kept in $REL"; exit 2; }
	trap '' HUP PIPE
	lock || exit 2
	FILES=$(cat "$D/FILES")
	owners_for
	say "rollback of $(basename "$D"): $(echo $FILES)"
	if [ -n "$restarted" ] && ! wait_idle "$force"; then
		say "NOT ROLLED BACK: $why (use --force)"
		rmdir "$R/deploy.lock" 2> /dev/null
		exit 2
	fi
	begin_switch
	restore_old
	restart "$restarted"
	touch "$D/UNDONE"
	prev=""
	for d in $(ls -1d "$REL"/*/ 2> /dev/null | sort -r); do
		grep -q "^PASS" "$d/RESULT" 2> /dev/null && [ ! -f "$d/UNDONE" ] && { prev=$(basename "$d"); break; }
	done
	echo "${prev:-before-$(basename "$D")}" > "$A/VERSION"
	rc=0
	if wait_healthy; then
		say "ROLLED BACK: the files from before $(basename "$D") are back and healthy $(($(up) - t0)) s after the switch"
	else
		say "ROLLED BACK BUT NOT HEALTHY: $why. sv.sh keeps trying; see release.sh status"
		rc=1
	fi
	rm -f "$R/sv/deploy.hold"
	rmdir "$R/deploy.lock" 2> /dev/null
	exit $rc
}

status() {
	ipaddr=$(ip -4 -o addr show wlan0 2> /dev/null | awk '{ print $4 }' | cut -d/ -f1)
	echo "Strawberry clock at ${ipaddr:-no Wi-Fi address}, name on the network: $(pgrep -f "$A/mdns.py" > /dev/null && echo strawberry.local || echo "none (mdns.py is not running)")"
	v=$(cat "$A/VERSION" 2> /dev/null)
	if [ -n "$v" ] && [ -f "$REL/$v/MANIFEST" ]; then
		manifest > "$R/sv/manifest.now"
		ch=$(awk 'NR==FNR { m[$2] = $1; next } m[$2] != $1 { print $2 }' "$REL/$v/MANIFEST" "$R/sv/manifest.now")
		echo "version: $v, files changed outside deploy.sh since: $(echo ${ch:-none})"
	else
		echo "version: ${v:-not deployed with the new deploy.sh yet}"
	fi
	last=$(ls -1d "$REL"/*/ 2> /dev/null | sort -r | head -n 1)
	[ -n "$last" ] && echo "last deploy: $(basename "$last"): $(cat "$last/RESULT" 2> /dev/null || echo "no result (still running, or interrupted)")"
	[ -f "$A/sv.sh" ] && sh "$A/sv.sh" status
	awk 'NR == 3 { printf "Wi-Fi: signal %d dBm\n", $4 - 256 }' /proc/net/wireless 2> /dev/null
	echo "now: $(b=$(busy); echo "${b:-idle}")"
}

setup() {
	# brightness.py replaces the stock autobright daemon
	if grep -q "^::respawn:/usr/local/bin/autobright" /etc/inittab && [ -f "$A/brightness.py" ]; then
		sed -i "s|^::respawn:/usr/local/bin/autobright.*|::respawn:/bin/sh -c \"while [ ! -f /data/strawberry/brightness.py ]; do sleep 1; done; exec /usr/bin/python3 /data/strawberry/brightness.py >>/var/log/strawberry-brightness.log 2>\&1\"|" /etc/inittab
		kill -HUP 1; sleep 1; killall autobright 2> /dev/null
	fi
	# netwatch.sh: Wi-Fi watchdog and network log in /data/netwatch/
	if [ -f "$A/netwatch.sh" ] && ! grep -q "netwatch.sh" /etc/inittab; then
		printf '%s\n' "# Wi-Fi watchdog and persistent network log (/data/netwatch/net.log)." \
			"::respawn:/bin/sh -c \"while [ ! -f /data/strawberry/netwatch.sh ]; do sleep 1; done; exec /bin/sh /data/strawberry/netwatch.sh\"" >> /etc/inittab
		kill -HUP 1
	fi
	[ -f "$A/sv.sh" ] && ! grep -q "sv.sh run assistant" /etc/inittab && sh "$A/sv.sh" install
	if [ -f "$A/mdns.py" ] && ! grep -q "strawberry/mdns.py" /etc/inittab; then
		cp -p /etc/inittab /etc/inittab.pre-mdns
		printf '%s\n' "# Answers \"strawberry.local\" on the home network (mdns.py)." \
			"::respawn:/bin/sh -c \"/usr/bin/python3 /data/strawberry/mdns.py >>/var/log/strawberry-mdns.log 2>&1; sleep 10\"" >> /etc/inittab
		kill -HUP 1
		echo "inittab now starts mdns.py (old file: /etc/inittab.pre-mdns)"
	fi
	return 0
}

case $1 in
apply) apply "$2" "$3" ;;
rollback) mkdir -p "$REL" "$R/sv"; rollback "$2" ;;
status) mkdir -p "$R/sv"; status ;;
log)
	d=$REL/$2
	[ -n "$2" ] || d=$(ls -1d "$REL"/*/ 2> /dev/null | sort -r | head -n 1)
	cat "${d%/}/log" 2> /dev/null || echo "no deploy log"
	;;
setup) setup ;;
*) echo "usage: release.sh apply STAMP [force] | rollback [force] | status | log [STAMP] | setup" >&2; exit 2 ;;
esac
