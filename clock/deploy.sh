#!/usr/bin/env bash
# Strawberry: deploy to the clock over Wi-Fi, with a health check and an automatic rollback.
# The full story is in docs/DEPLOY.md.
#
#   deploy.sh [--force] [--config] [--dry-run] [FILE...]
#                         upload the files that differ from the clock (all of *.py, *.sh and
#                         models/, or only FILE...), check them on the clock, switch them in
#                         when she is idle, restart only what changed, and wait for the
#                         heartbeats. Ends with PASS or ROLLED BACK.
#   deploy.sh status      version, uptime, heartbeats, last crash, Wi-Fi signal, free space
#   deploy.sh rollback [--force]   undo the last deploy that passed
#   deploy.sh log         what the last deploy wrote on the clock
#   deploy.sh ssh [CMD]   a shell (or one command) on the clock
#
#   --force    don't wait for music, a video or a conversation to end
#   --config   also deploy config.json (it holds the API keys; left alone otherwise)
#   --host H   the clock's name or address. Otherwise: $STRAWBERRY_HOST, then HOST=... in
#              clock/deploy.conf, then strawberry.local, then the address that worked last
#              time.
#   SSH key:   $STRAWBERRY_SSH_KEY, then KEY=... in clock/deploy.conf, then ~/.ssh/id_ed25519.
#
# Exit code: 0 PASS or nothing to do, 1 ROLLED BACK, 2 not deployed, 3 clock not reachable.
set -uo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
APP=/data/strawberry
DEFAULT_IP=""   # optional last-resort address; leave empty and use deploy.conf or --host
LAST_FILE="$DIR/.deploy_host"
# The clock's ssh host key is remembered in clock/.deploy_known_hosts under one alias, so the
# same clock is accepted at any address and another device at its old address is refused.
SSH_KEY=${STRAWBERRY_SSH_KEY:-}
[ -z "$SSH_KEY" ] && [ -f "$DIR/deploy.conf" ] && SSH_KEY=$(sed -n 's/^KEY=//p' "$DIR/deploy.conf" | head -n 1)
SSH_KEY=${SSH_KEY:-$HOME/.ssh/id_ed25519}
SSH_KEY=${SSH_KEY/#\~/$HOME}
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=6 -o LogLevel=ERROR
  -o HostKeyAlias=strawberry-clock -o StrictHostKeyChecking=accept-new
  -o UserKnownHostsFile="$DIR/.deploy_known_hosts"
  -o ServerAliveInterval=5 -o ServerAliveCountMax=3
  -o ControlMaster=auto -o ControlPath=/tmp/sb-deploy-%C -o ControlPersist=20
  -i "$SSH_KEY")

HOST_ARG=""; FORCE=""; WITH_CONFIG=""; DRY=""; CMD=deploy; ARGS=()
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST_ARG=${2:-}; shift ;;
    --host=*) HOST_ARG=${1#--host=} ;;
    --force) FORCE=force ;;
    --config) WITH_CONFIG=1 ;;
    --dry-run) DRY=1 ;;
    -h | --help) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    status | rollback | log | ssh) if [ ${#ARGS[@]} -eq 0 ] && [ "$CMD" = deploy ]; then CMD=$1; else ARGS+=("$1"); fi ;;
    [0-9]*.[0-9]*.[0-9]*.[0-9]*) if [ "$CMD" = deploy ] && [ ! -f "$DIR/$1" ]; then HOST_ARG=$1; else ARGS+=("$1"); fi ;;  # the old "deploy.sh IP"
    *) ARGS+=("$1") ;;
  esac
  shift
done

HOST=""
on_clock() { ssh "${SSH_OPTS[@]}" "root@$HOST" "$@"; }

find_clock() {
  local tried="" h conf_host="" last=""
  [ -f "$DIR/deploy.conf" ] && conf_host=$(sed -n 's/^HOST=//p' "$DIR/deploy.conf" | head -n 1)
  [ -f "$LAST_FILE" ] && last=$(head -n 1 "$LAST_FILE")
  for h in "$HOST_ARG" "${STRAWBERRY_HOST:-}" "$conf_host" strawberry.local "$last" "$DEFAULT_IP"; do
    [ -n "$h" ] || continue
    case " $tried " in *" $h "*) continue ;; esac
    tried="$tried $h"
    HOST=$h
    if on_clock "test -d $APP" 2>/dev/null; then
      [ "$h" = "$last" ] || echo "$h" > "$LAST_FILE"
      return 0
    fi
  done
  HOST=""
  echo "The clock did not answer at:$tried" >&2
  echo "Is the face on? A Wi-Fi stall heals by itself within a few minutes (netwatch.sh). If it stays" >&2
  echo "away, look up its address in the router, or pull the power plug for ten seconds. See DEPLOY.md." >&2
  return 3
}

case $CMD in
  status)
    find_clock || exit 3
    echo "Reached the clock as $HOST"
    on_clock "if [ -f $APP/release.sh ]; then sh $APP/release.sh status; else sh $APP/sv.sh status; fi"
    exit $?
    ;;
  log)
    find_clock || exit 3
    on_clock "sh $APP/release.sh log ${ARGS[0]:-}"
    exit $?
    ;;
  rollback)
    find_clock || exit 3
    on_clock "sh $APP/release.sh rollback $FORCE"
    exit $?
    ;;
  ssh)
    find_clock || exit 3
    if [ ${#ARGS[@]} -gt 0 ]; then on_clock "${ARGS[@]}"; else ssh "${SSH_OPTS[@]}" -o BatchMode=no -t "root@$HOST"; fi
    exit $?
    ;;
esac

# ------------------------------------------------------------------------------------ deploy
cd "$DIR" || exit 2
FILES=()
if [ ${#ARGS[@]} -gt 0 ]; then
  for f in "${ARGS[@]}"; do
    f=${f#./}; f=${f#clock/}
    [ -f "$f" ] || { echo "no such file in clock/: $f" >&2; exit 2; }
    [ "$f" = deploy.sh ] && continue
    FILES+=("$f")
  done
else
  for f in *.py *.sh models/*.onnx models/*.npz; do
    [ -f "$f" ] && [ "$f" != deploy.sh ] && FILES+=("$f")
  done
  [ -n "$WITH_CONFIG" ] && FILES+=(config.json)
fi

[ ${#FILES[@]} -gt 0 ] || { echo "nothing to deploy"; exit 0; }
sh -n release.sh || { echo "clock/release.sh has a syntax error, not deploying" >&2; exit 2; }

find_clock || exit 3
echo "Clock: $HOST"

REMOTE=$(on_clock "cd $APP && md5sum *.py *.sh config.json models/* 2>/dev/null; echo ==; cat RECOVERED 2>/dev/null; true") || { echo "could not read the clock's files" >&2; exit 3; }
SUMS=${REMOTE%%==*}
FLAG=${REMOTE#*==}
if [ -n "${FLAG//[[:space:]]/}" ]; then
  echo "NOTE: the clock rolled files back by itself since the last deploy (sv.sh):"
  echo "$FLAG" | sed '/^$/d; s/^/    /'
  echo "  This deploy puts your local versions back. If one of them was the cause, it will fail the health check again."
fi

CHANGED=()
for f in "${FILES[@]}"; do
  theirs=$(echo "$SUMS" | awk -v f="$f" '$2 == f { print $1 }')
  [ "$(md5 -q "$f")" = "$theirs" ] || CHANGED+=("$f")
done
if [ -z "$WITH_CONFIG" ] && [ ${#ARGS[@]} -eq 0 ]; then
  theirs=$(echo "$SUMS" | awk '$2 == "config.json" { print $1 }')
  [ "$(md5 -q config.json 2>/dev/null)" = "$theirs" ] || echo "config.json differs from the clock's and is left alone (add --config to deploy it)."
  only=$(echo "$SUMS" | awk '{ print $2 }' | while read -r f; do [ -n "$f" ] && [ ! -f "$f" ] && printf '%s ' "$f"; done)
  [ -n "$only" ] && echo "On the clock but not in clock/ here (left alone): $only"
fi
if [ ${#CHANGED[@]} -eq 0 ]; then
  echo "Nothing to deploy: the clock already has these ${#FILES[@]} file(s)."
  exit 0
fi
echo "To deploy: ${CHANGED[*]}"
[ -n "$DRY" ] && exit 0

STAMP=$(date +%Y%m%d-%H%M%S)
STAGE=$APP/staging/$STAMP
TMP=$(mktemp -d "${TMPDIR:-/tmp}/sbdeploy.XXXXXX")
trap 'rm -rf "$TMP"' EXIT
for f in "${CHANGED[@]}"; do printf '%s  %s\n' "$(md5 -q "$f")" "$f"; done > "$TMP/MD5"

on_clock "mkdir -p $STAGE/files && chmod 700 $APP/staging" || { echo "could not make the staging folder" >&2; exit 2; }
COPYFILE_DISABLE=1 tar -cf - --format ustar "${CHANGED[@]}" | on_clock "cd $STAGE/files && tar -xf -" || { echo "upload failed, nothing changed on the clock" >&2; exit 2; }
on_clock "cat > $STAGE/MD5" < "$TMP/MD5" || { echo "upload failed, nothing changed on the clock" >&2; exit 2; }
on_clock "cat > $STAGE/release.sh" < "$DIR/release.sh" || { echo "upload failed, nothing changed on the clock" >&2; exit 2; }
echo "Uploaded to $STAGE"

# The switch runs detached on the clock, so losing Wi-Fi now cannot leave it half done. This
# only follows its log.
on_clock "sh -s $STAMP $FORCE" <<'EOF'
cd /data/strawberry || exit 1
D=releases/$1
setsid sh staging/$1/release.sh apply "$1" "$2" < /dev/null > /dev/null 2>&1 &
n=0
show() {
	[ -f $D/log ] || return 0
	t=$(wc -l < $D/log)
	[ "$t" -gt "$n" ] && { sed -n "$((n + 1)),${t}p" $D/log | sed 's/^/  clock /'; n=$t; }
}
i=0
while [ ! -f $D/RESULT ]; do
	show; sleep 1; i=$((i + 1))
	[ $i -gt 20 ] && [ ! -f $D/log ] && exit 9  # release.sh never started
done
show
EOF
followed=$?
if [ $followed -eq 9 ]; then
  echo "NOT DEPLOYED: release.sh did not start on the clock, nothing changed there." >&2
  exit 2
fi

RESULT=""
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18; do
  RESULT=$(on_clock "cat $APP/releases/$STAMP/RESULT" 2>/dev/null) && [ -n "$RESULT" ] && break
  [ $followed -eq 0 ] || echo "lost the connection; the clock finishes the switch (or the rollback) by itself. Asking again..." >&2
  sleep 10
done
echo
if [ -z "$RESULT" ]; then
  echo "NO ANSWER: the clock stopped answering during the deploy. It finishes by itself; run \"deploy.sh status\" when it is back."
  exit 3
fi
echo "$RESULT"
case $RESULT in
  PASS*) exit 0 ;;
  "ROLLED BACK"*) exit 1 ;;
  *) exit 2 ;;
esac
