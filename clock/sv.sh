#!/bin/sh
# Strawberry supervisor: crash reports, backoff, hang restarts and a way back to the
# last version that worked. Plain busybox sh; runs from /etc/inittab (see "install" below).
#
#   sv.sh run NAME    start one process (assistant, ui, brightness) and wait for it. When it ends:
#                     - clean up what it left behind (arecord, ffmpeg, mpg123, piper ...),
#                     - if it crashed or hung: write a report with its last 30 log lines to
#                       /data/strawberry/crash/, wait a little longer after each failure in a row
#                       (1, 3, 10, 30, 60 s), and after 3 failures within 5 minutes put the last
#                       good set of files back if the files have changed since ("[RECOVER]"),
#                     - then exit, and init starts "sv.sh run NAME" again.
#                     A plain kill (SIGTERM) of the process is a wanted restart: no report, no wait.
#   sv.sh watch       every 5 s: restart a process whose heartbeat (heartbeat.py) is too old.
#                     Every 30 s: put the good config.json back if the live one stopped parsing.
#                     Every 60 s: once everything has run 10 minutes without a failure, copy the
#                     app set (*.py, *.sh, config.json, models) to /data/strawberry/good/; keep
#                     the logs and the crash folder small.
#   sv.sh status      what runs, since when, heartbeats, failures, last crash, good set, disk.
#   sv.sh install     point /etc/inittab at this script (once; keeps /etc/inittab.pre-sv).
#   sv.sh uninstall   put /etc/inittab.pre-sv back.
#   sv.sh rollback    put the good set back now, by hand.
#
# Deploys go through release.sh. While it checks a deploy it writes
# /run/strawberry/sv/deploy.hold and this script leaves the rollback to it.
#
# It never reboots the clock. Wi-Fi healing and its reboot rules stay in netwatch.sh; a frozen
# kernel is covered by the hardware watchdog that inittab already runs.
# Times are the kernel's uptime, not the wall clock (no battery: 2009 at boot until NTP steps it).

APP=${SV_APP:-/data/strawberry}
RUNB=${SV_RUN:-/run/strawberry}
LOGD=${SV_LOGDIR:-/var/log}
INITTAB=${SV_INITTAB:-/etc/inittab}
RUN=$RUNB/sv
CRASH=$APP/crash
GOOD=$APP/good
SVLOG=$LOGD/strawberry-sv.log
PROCS="assistant ui brightness"

FAIL_WIN=${SV_FAIL_WIN:-300}       # failures within this many seconds ...
FAIL_MAX=${SV_FAIL_MAX:-3}         # ... this many of them: roll back
GOOD_AFTER=${SV_GOOD_AFTER:-600}   # healthy this long: the running files become the good set
WATCH_EVERY=${SV_WATCH_EVERY:-5}
START_GRACE=${SV_START_GRACE:-120} # a process may take this long to send its first heartbeat
LOG_MAX_KB=${SV_LOG_MAX_KB:-4096}

up() { read -r u _ < /proc/uptime; echo "${u%%.*}"; }
log() { echo "$(date '+%m-%d %H:%M:%S') $*" >> "$SVLOG"; }
stamp() { date +%Y%m%d-%H%M%S; }

cmd_of() {
	case $1 in
	assistant) echo "${SV_PY_ASSISTANT:-/data/venv/bin/python3} $APP/assistant.py" ;;
	ui) echo "/usr/bin/python3 $APP/ui.py" ;;
	brightness) echo "/usr/bin/python3 $APP/brightness.py" ;;
	esac
}
log_of() { echo "$LOGD/strawberry-$1.log"; }
# which process has to be restarted before a changed file counts as "running"
owner_of() {
	case $1 in
	ui.py) echo ui ;;
	brightness.py) echo brightness ;;
	*.sh | config.json | mdns.py) ;;  # mdns.py runs by itself from inittab
	*) echo assistant ;;
	esac
}
appset() { (cd "$1" 2>/dev/null && ls *.py *.sh config.json models/*.onnx models/*.npz 2>/dev/null); }
manifest() { (cd "$1" 2>/dev/null && md5sum $(appset "$1") 2>/dev/null); }
sigs() { (cd "$1" 2>/dev/null && stat -c '%Y %s %n' $(appset "$1") 2>/dev/null); }
alive() { [ -n "$1" ] && [ -d "/proc/$1" ]; }
pid_of() { cat "$RUN/$1.pid" 2>/dev/null; }

# files of the good set whose live copy is different or gone
to_restore() {
	[ -f "$GOOD/MANIFEST" ] || return 0
	manifest "$APP" > "$RUN/live.md5.$$"
	awk 'NR==FNR { l[$2] = $1; next } l[$2] != $1 { print $2 }' "$RUN/live.md5.$$" "$GOOD/MANIFEST"
	rm -f "$RUN/live.md5.$$"
}

flag() {  # the next deploy (and "status") shows this
	{ echo "when: $(date)"; echo "$@"; echo; } >> "$APP/RECOVERED"
}

# rollback WHY [NAME]: put the good files back; restart the processes that run them (not NAME,
# its launcher is about to start it again anyway). Returns 1 if there was nothing to put back.
rollback() {
	[ -f "$GOOD/MANIFEST" ] || { log "no good set yet, cannot roll back ($1)"; return 1; }
	mkdir "$RUN/rollback.lock" 2>/dev/null || return 1
	list=$(to_restore)
	if [ -z "$list" ]; then
		rmdir "$RUN/rollback.lock"
		log "$1, but the files are the good set already: not a bad update, only waiting longer"
		return 1
	fi
	bad="$APP/bad/$(stamp)"
	mkdir -p "$bad/models"; chmod 700 "$APP/bad" "$bad"
	owners=""
	for f in $list; do
		[ -f "$APP/$f" ] && cp -p "$APP/$f" "$bad/$f"
		cp -p "$GOOD/$f" "$APP/$f.sv-new" && mv -f "$APP/$f.sv-new" "$APP/$f"
		owners="$owners $(owner_of "$f")"
	done
	msg="[RECOVER] $1: put the last good version back for: $(echo $list). The replaced files are in $bad"
	log "$msg"
	echo "$msg" >> "$(log_of assistant)"
	flag "why: $1
restored: $(echo $list)
replaced files kept in: $bad"
	rm -f "$RUN"/*.fails
	for p in $PROCS; do
		[ "$p" = "$2" ] && continue
		case " $owners " in *" $p "*) kill "$(pid_of "$p")" 2>/dev/null ;; esac
	done
	ls -1dt "$APP"/bad/*/ 2>/dev/null | tail -n +6 | xargs rm -rf 2>/dev/null
	rmdir "$RUN/rollback.lock"
	return 0
}

# ---------------------------------------------------------------------------------- run NAME
sweep() {  # what the process left behind. Only as session leader (init makes us one): by hand
	# from an ssh shell the session holds the login shell too.
	read -r _ _ _ _ _ sid _ < /proc/$$/stat
	[ "$sid" = "$$" ] || return 0
	for sig in TERM KILL; do
		left=""
		for p in $(pgrep -s "$$"); do [ "$p" = "$$" ] || { kill -$sig "$p" 2>/dev/null && left=1; }; done
		[ -n "$left" ] || break
		[ $sig = TERM ] && sleep 1
	done
}

report() {  # NAME WHY RC RAN -> a crash report, newest 30 kept
	mkdir -p "$CRASH" && chmod 700 "$CRASH"
	f="$CRASH/$(stamp)-$1-${2%%[: ]*}.txt"
	{
		echo "process: $1"
		echo "what: $2 (exit code $3)"
		echo "ran for: $4 s"
		echo "when: $(date)   uptime $(up) s"
		echo "memory: $(awk '/MemAvailable/ { print int($2 / 1024) " MB available" }' /proc/meminfo)"
		echo "disk free: $(df -k / "$APP" 2>/dev/null | awk 'NR > 1 { printf "%s %d MB  ", $6, $4 / 1024 }')"
		echo "files changed since the good set: $(echo $(to_restore))"
		echo "--- last 30 lines of $(log_of "$1")"
		tail -c 30000 "$(log_of "$1")" 2>/dev/null | tr -d '\000' | tail -n 30
	} > "$f" 2>/dev/null
	chmod 600 "$f" 2>/dev/null
	ls -1t "$CRASH"/*.txt 2>/dev/null | tail -n +31 | xargs rm -f 2>/dev/null
	echo "$f"
}

run() {
	name=$1
	cmd=$(cmd_of "$name")
	[ -n "$cmd" ] || { echo "sv.sh: no such process: $name" >&2; sleep 5; exit 1; }
	script=${cmd##* }
	plog=$(log_of "$name")
	mkdir -p "$RUN"
	while [ ! -f "$script" ]; do sleep 1; done

	# never two copies of one process (a copy started by an old inittab line, or a launcher that
	# was killed without its child), and for the assistant no stale reader on the microphone
	for p in $(pgrep -f "^$cmd\$"); do
		log "$name: another copy was running (pid $p), stopping it"
		kill "$p" 2>/dev/null
	done
	i=0
	while [ -n "$(pgrep -f "^$cmd\$")" ] && [ $i -lt 5 ]; do sleep 1; i=$((i + 1)); done
	for p in $(pgrep -f "^$cmd\$"); do kill -KILL "$p" 2>/dev/null; done
	[ "$name" = assistant ] && [ -z "$SV_APP" ] && pkill -KILL -f "^arecord -q -D hw:0,1 " 2>/dev/null

	rm -f "$RUNB/hb.$name" "$RUN/$name.why"
	start=$(up)
	echo "$start" > "$RUN/$name.start"
	$cmd >> "$plog" 2>&1 &
	child=$!
	echo "$child" > "$RUN/$name.pid"
	trap 'kill $child 2>/dev/null; wait $child 2>/dev/null; sweep; exit 0' TERM INT HUP
	wait "$child"
	rc=$?
	trap '' TERM INT HUP
	ran=$(($(up) - start))
	sweep

	why=$(cat "$RUN/$name.why" 2>/dev/null)
	rm -f "$RUN/$name.why"
	if [ -z "$why" ] && [ "$rc" = 143 ]; then
		log "$name was stopped on purpose after $ran s (SIGTERM), starting it again"
		exit 0
	fi
	[ -n "$why" ] || why="crash"
	rep=$(report "$name" "$why" "$rc" "$ran")

	now=$(up)
	echo "$now" >> "$RUN/$name.fails"
	n=0; m=0; keep=""
	for t in $(cat "$RUN/$name.fails"); do
		[ $((now - t)) -le "$FAIL_WIN" ] && n=$((n + 1))
		[ $((now - t)) -le 900 ] && { m=$((m + 1)); keep="$keep $t"; }
	done
	printf '%s\n' $keep > "$RUN/$name.fails"
	log "$name: $why, exit code $rc after $ran s (failure $n in $FAIL_WIN s). Report: $rep"

	# a deploy in progress (release.sh) watches these failures itself and puts back
	# exactly the files it replaced; deploy.hold is the uptime until which that is its job
	hold=$(cat "$RUN/deploy.hold" 2>/dev/null)
	case $hold in '' | *[!0-9]*) hold=0 ;; esac
	if [ "$now" -lt "$hold" ]; then
		log "$name: a deploy is being checked by release.sh, the rollback is left to it"
	elif [ "$n" -ge "$FAIL_MAX" ] && rollback "$name failed $n times in $FAIL_WIN s" "$name"; then
		sleep 1
		exit 0
	fi
	case $m in 1) w=1 ;; 2) w=3 ;; 3) w=10 ;; 4) w=30 ;; *) w=60 ;; esac
	[ "$w" -gt 1 ] && log "$name: waiting $w s before the next start"
	sleep "$w"
	exit 0
}

# ------------------------------------------------------------------------------------- watch
check_hb() {
	name=$1
	pid=$(pid_of "$name")
	alive "$pid" || return 0
	start=$(cat "$RUN/$name.start" 2>/dev/null) || return 0
	b=""; allow=""
	[ -f "$RUNB/hb.$name" ] && read -r b allow < "$RUNB/hb.$name"
	b=${b%%.*}
	case $b in
	'' | *[!0-9]*)
		# no heartbeat yet: a hang only if this version of the program sends heartbeats at all
		[ $((now - start)) -gt "$START_GRACE" ] || return 0
		cmd=$(cmd_of "$name")
		grep -q "heartbeat" "${cmd##* }" 2>/dev/null || return 0
		why="hang: no heartbeat $((now - start)) s after its start"
		;;
	*)
		case $allow in '' | *[!0-9]*) allow=60 ;; esac
		[ "$allow" -lt 20 ] && allow=20
		[ "$allow" -gt 900 ] && allow=900
		[ $((now - b)) -gt "$allow" ] || return 0
		why="hang: no heartbeat for $((now - b)) s (it allowed $allow s)"
		;;
	esac
	log "$name: $why, restarting it (pid $pid)"
	echo "$why" > "$RUN/$name.why"
	kill "$pid" 2>/dev/null
	i=0
	while alive "$pid" && [ $i -lt 3 ]; do sleep 1; i=$((i + 1)); done
	alive "$pid" && kill -KILL "$pid" 2>/dev/null
}

check_config() {
	sig=$(stat -c '%Y %s' "$APP/config.json" 2>/dev/null)
	[ -n "$sig" ] && [ "$sig" = "$cfg_ok" ] && return 0
	if [ -n "$sig" ] && /usr/bin/python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if isinstance(d, dict) and d else 1)' "$APP/config.json" 2>/dev/null; then
		cfg_ok=$sig
		return 0
	fi
	# seen broken twice in a row with the same size and time: not just caught half written
	if [ "$sig" != "$cfg_bad" ]; then cfg_bad=$sig; return 0; fi
	[ "$cfg_told" = "$sig" ] && return 0
	cfg_told=$sig
	if [ -f "$GOOD/config.json" ]; then
		keep="$APP/config.json.broken-$(stamp)"
		[ -f "$APP/config.json" ] && cp -p "$APP/config.json" "$keep"
		cp -p "$GOOD/config.json" "$APP/config.json.sv-new" && mv -f "$APP/config.json.sv-new" "$APP/config.json"
		msg="[RECOVER] config.json was missing or not valid JSON: put the last good one back (the broken one is $keep)"
		log "$msg"
		echo "$msg" >> "$(log_of assistant)"
		flag "why: config.json was missing or not valid JSON
restored: config.json
broken copy: $keep"
		ls -1t "$APP"/config.json.broken-* 2>/dev/null | tail -n +4 | xargs rm -f 2>/dev/null
		cfg_bad=""; cfg_told=""
	else
		log "config.json is missing or not valid JSON and there is no good copy yet: she is deaf until it is fixed"
	fi
}

snapshot_good() {
	[ "$(date +%Y)" -ge 2024 ] || return 0  # the wall clock is not set yet: file ages mean nothing
	for p in $PROCS; do
		alive "$(pid_of "$p")" || return 0
		[ $((now - $(cat "$RUN/$p.start" 2>/dev/null || echo "$now"))) -ge "$GOOD_AFTER" ] || return 0
		for t in $(cat "$RUN/$p.fails" 2>/dev/null); do
			[ $((now - t)) -ge "$GOOD_AFTER" ] || return 0
		done
	done
	sigs "$APP" > "$RUN/sig.now"
	[ -s "$RUN/sig.now" ] || return 0
	cmp -s "$RUN/sig.now" "$GOOD/SIG" 2>/dev/null && return 0
	wall=$(date +%s)
	if [ -f "$GOOD/SIG" ]; then  # "mtime:name" of every live file that is new or different
		changed=$(awk 'NR==FNR { g[$0] = 1; next } !g[$0] { print $1 ":" $3 }' "$GOOD/SIG" "$RUN/sig.now")
	else
		changed=$(awk '{ print $1 ":" $3 }' "$RUN/sig.now")
	fi
	wait_why=""
	for e in $changed; do
		mt=${e%%:*}; f=${e#*:}
		fage=$((wall - mt))
		[ "$fage" -ge "$GOOD_AFTER" ] || { wait_why="$f changed $fage s ago"; break; }
		o=$(owner_of "$f")
		[ -n "$o" ] || continue
		page=$((now - $(cat "$RUN/$o.start")))
		[ "$page" -le "$fage" ] || { wait_why="$o has not been restarted since $f changed"; break; }
	done
	if [ -n "$wait_why" ]; then
		[ "$wait_why" = "$good_told" ] || log "good set not updated yet: $wait_why"
		good_told=$wait_why
		return 0
	fi
	good_told=""
	mkdir -p "$GOOD/models" && chmod 700 "$GOOD"
	for e in $changed; do
		f=${e#*:}
		cp -p "$APP/$f" "$GOOD/$f.sv-new" && mv -f "$GOOD/$f.sv-new" "$GOOD/$f"
	done
	for f in $(appset "$GOOD"); do [ -f "$APP/$f" ] || rm -f "$GOOD/$f"; done
	manifest "$GOOD" > "$GOOD/MANIFEST.new" && mv -f "$GOOD/MANIFEST.new" "$GOOD/MANIFEST"
	sigs "$GOOD" > "$GOOD/SIG"
	log "[GOOD] everything has run $GOOD_AFTER s without a failure: good set updated with $(echo $(for e in $changed; do echo "${e#*:}"; done))"
}

housekeeping() {
	for f in "$LOGD"/strawberry-assistant.log "$LOGD"/strawberry-ui.log "$LOGD"/strawberry-brightness.log "$SVLOG"; do
		kb=$(du -k "$f" 2>/dev/null | cut -f1)
		[ "${kb:-0}" -gt "$LOG_MAX_KB" ] || continue
		tail -c 1000000 "$f" > "$f.1" 2>/dev/null
		: > "$f"  # the writers have it open for append, so they carry on at the new end
		log "log $f was $kb KB: kept the last 1 MB as $f.1 and emptied it"
	done
	for d in / "$APP"; do
		mb=$(df -k "$d" 2>/dev/null | awk 'NR > 1 { print int($4 / 1024) }')
		[ "${mb:-999}" -lt 20 ] || continue
		[ $((now - ${disk_told:-0})) -gt 3600 ] || continue
		disk_told=$now
		log "disk almost full: $mb MB free on $d"
	done
}

watch() {
	mkdir -p "$RUN"
	echo $$ > "$RUN/watch.pid"
	log "watcher started (pid $$)"
	cfg_ok=""; cfg_bad=""; cfg_told=""; good_told=""; disk_told=0
	tick=0
	while :; do
		now=$(up)
		for p in $PROCS; do check_hb "$p"; done
		tick=$((tick + 1))
		[ $((tick % 6)) = 0 ] && check_config
		[ $((tick % 12)) = 0 ] && { snapshot_good; housekeeping; }
		sleep "$WATCH_EVERY"
	done
}

# ------------------------------------------------------------------------------------ status
status() {
	now=$(up)
	echo "clock time $(date '+%Y-%m-%d %H:%M:%S'), up $((now / 3600)) h $((now % 3600 / 60)) min"
	for p in $PROCS; do
		pid=$(pid_of "$p")
		if alive "$pid"; then
			line="running, pid $pid, for $((now - $(cat "$RUN/$p.start" 2>/dev/null || echo "$now"))) s"
		else
			pid=$(pgrep -f "^$(cmd_of "$p")\$" | head -n 1)
			[ -n "$pid" ] && line="running, pid $pid (not under sv.sh)" || line="NOT RUNNING"
		fi
		b=""; allow=""
		[ -f "$RUNB/hb.$p" ] && read -r b allow < "$RUNB/hb.$p"
		[ -n "$b" ] && line="$line, heartbeat $((now - ${b%%.*})) s ago (limit $allow s)" || line="$line, no heartbeat"
		n=0
		for t in $(cat "$RUN/$p.fails" 2>/dev/null); do n=$((n + 1)); done
		echo "  $p: $line, $n failures in the last 15 min"
	done
	wp=$(cat "$RUN/watch.pid" 2>/dev/null)
	alive "$wp" && echo "  watcher: running, pid $wp" || echo "  watcher: NOT RUNNING"
	last=$(ls -1t "$CRASH"/*.txt 2>/dev/null | head -n 1)
	echo "last crash report: ${last:-none} ($(ls -1 "$CRASH"/*.txt 2>/dev/null | wc -l) kept)"
	if [ -f "$GOOD/MANIFEST" ]; then
		diff=$(echo $(to_restore))
		echo "good set: saved $(date -r "$GOOD/MANIFEST" '+%Y-%m-%d %H:%M'), live files that differ: ${diff:-none}"
	else
		echo "good set: none yet"
	fi
	[ -f "$APP/RECOVERED" ] && { echo "RECOVERED flag (delete $APP/RECOVERED once read):"; sed 's/^/    /' "$APP/RECOVERED"; }
	echo "free: $(df -k / "$APP" 2>/dev/null | awk 'NR > 1 { printf "%s %d MB  ", $6, $4 / 1024 }') memory $(awk '/MemAvailable/ { print int($2 / 1024) }' /proc/meminfo) MB"
	tail -n 5 "$SVLOG" 2>/dev/null | sed 's/^/  log: /'
}

# ----------------------------------------------------------------------------------- install
# Each line tries this script, then the copy in good/, then starts the program the old way, so a
# broken sv.sh cannot keep Strawberry from starting.
tab_line() {  # NAME "fallback command"
	s=/data/strawberry
	echo "::respawn:/bin/sh -c \"sh -n $s/sv.sh 2>/dev/null && exec /bin/sh $s/sv.sh $1; sh -n $s/good/sv.sh 2>/dev/null && exec /bin/sh $s/good/sv.sh $1; sleep 2; $2\""
}

install() {
	if grep -q "sv.sh run assistant" "$INITTAB"; then
		echo "inittab already starts Strawberry through sv.sh"
		return 0
	fi
	for want in strawberry/ui.py strawberry/assistant.py strawberry/brightness.py; do
		[ "$(grep -c "^::respawn:.*$want" "$INITTAB")" = 1 ] || { echo "inittab: expected one line for $want, nothing changed" >&2; return 1; }
	done
	cp -p "$INITTAB" "$INITTAB.pre-sv"
	{
		while IFS= read -r l; do
			case $l in
			"::respawn:"*strawberry/ui.py*) tab_line "run ui" "exec /usr/bin/python3 /data/strawberry/ui.py >>/var/log/strawberry-ui.log 2>&1" ;;
			"::respawn:"*strawberry/assistant.py*) tab_line "run assistant" "exec /data/venv/bin/python3 /data/strawberry/assistant.py >>/var/log/strawberry-assistant.log 2>&1" ;;
			"::respawn:"*strawberry/brightness.py*) tab_line "run brightness" "exec /usr/bin/python3 /data/strawberry/brightness.py >>/var/log/strawberry-brightness.log 2>&1" ;;
			*) printf '%s\n' "$l" ;;
			esac
		done < "$INITTAB.pre-sv"
		echo "# Strawberry supervisor (sv.sh): hang watchdog, good set, log rotation. See sv.sh."
		tab_line "watch" "sleep 30"
	} > "$INITTAB.new"
	[ "$(grep -c "^::respawn:.*sv.sh" "$INITTAB.new")" = 4 ] || { echo "inittab rewrite went wrong, nothing changed" >&2; rm -f "$INITTAB.new"; return 1; }
	mv -f "$INITTAB.new" "$INITTAB"
	[ -z "$SV_INITTAB" ] && kill -HUP 1
	echo "inittab now starts ui, assistant and brightness through sv.sh (old file: $INITTAB.pre-sv)"
}

uninstall() {
	[ -f "$INITTAB.pre-sv" ] || { echo "no $INITTAB.pre-sv" >&2; return 1; }
	cp -p "$INITTAB.pre-sv" "$INITTAB"
	[ -z "$SV_INITTAB" ] && kill -HUP 1
	echo "inittab is the old one again; the processes keep running until they are next restarted"
}

case $1 in
run) run "$2" ;;
watch) watch ;;
status) mkdir -p "$RUN"; status ;;
install) install ;;
uninstall) uninstall ;;
rollback) mkdir -p "$RUN"; rollback "asked for by hand" ;;
*) echo "usage: sv.sh run NAME | watch | status | install | uninstall | rollback" >&2; exit 2 ;;
esac
