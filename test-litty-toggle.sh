#!/usr/bin/env bash
# Checks the litty on/off key in .tmux.conf.local on a private tmux server with
# a stand-in litty. Usage: bash test-litty-toggle.sh
set -u
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch="$(dirname "$repo")/.$(basename "$repo")-scratch"
mkdir -p "$scratch" && h=$(mktemp -d "$scratch/litty.XXXXXX") || exit 1
real_tmux=$(command -v tmux)
t() { env -u TMUX HOME="$h" "$real_tmux" -S "$h/s" "$@"; }
trap 't kill-server 2>/dev/null; pkill -f "$h/.local/bin/litty daemon$"; rm -rf "$h"' EXIT
mkdir -p "$h/.local/bin" "$h/.config/litty"
cat > "$h/.local/bin/litty" <<'S'
#!/bin/sh
case $1 in
  daemon) while :; do sleep 0.2; done ;;
  status) if pgrep -f "$HOME/.local/bin/litty daemon$" >/dev/null; then echo litty:on; else echo litty:off; fi ;;
esac
S
chmod +x "$h/.local/bin/litty"
echo "run-shell -b '$h/.local/bin/litty daemon >/dev/null 2>&1; true'" > "$h/.config/litty/litty.tmux"
sed -n '/^# litty: /,/^# -- tpm/p' "$repo/.tmux.conf.local" > "$h/tmux.conf"
fail=0
expect() { # name, status
  for _ in $(seq 30); do s=$(HOME=$h "$h/.local/bin/litty" status); [ "$s" = "$2" ] && break; sleep 0.1; done
  if [ "$s" = "$2" ]; then echo "ok   - $1"; else echo "FAIL - $1: $s"; fail=1; fi
}
toggle() { # run what the key is bound to
  t list-keys -T litty 2>/dev/null | sed -n 's/^bind-key *-T litty *o *//p' > "$h/key"
  [ -s "$h/key" ] && t source-file "$h/key"
  sleep 1
}
start() { t -f "$h/tmux.conf" new-session -d -s x 'sleep 60'; sleep 0.5; }
start; expect "starts on" litty:on
toggle; expect "key turns it off" litty:off
t source-file "$h/tmux.conf"; sleep 0.7; expect "stays off after a config reload" litty:off
t kill-server; sleep 0.3; start; expect "stays off after a tmux restart" litty:off
toggle; expect "key turns it on again" litty:on
t source-file "$h/tmux.conf"; sleep 0.7; expect "stays on after a config reload" litty:on
exit $fail
