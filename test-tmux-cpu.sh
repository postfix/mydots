#!/usr/bin/env bash
# Checks the bundled tmux-cpu plugin's sample cache. Usage: ./test-tmux-cpu.sh [helpers.sh]
set -u
src=$(cd "$(dirname "$0")" && pwd)
helpers=${1:-$src/plugins/tmux-cpu/scripts/helpers.sh}
TMPDIR=$(mktemp -d) && export TMPDIR || exit 1
trap 'rm -rf "$TMPDIR"' EXIT
# shellcheck source=plugins/tmux-cpu/scripts/helpers.sh
source "$helpers"
cache=$(get_tmp_dir)/sample
mkdir -p "$(get_tmp_dir)"
failed=0
sample() { echo new; }
check() { # name, expected, first line of the cache file
  printf '%s\nold' "$3" >"$cache"
  got=$(cached_eval sample)
  if [ "$got" = "$2" ]; then echo "ok   $1"; else echo "FAIL $1: expected $2, got $got"; failed=1; fi
}
now=$(date +%s)
check "a recent sample is reused"               old "$now.5"
check "an old sample is replaced"               new "$((now - 60)).5"
check "a sample without a timestamp is replaced" new "Linux 7.1.13 (warhammer)"
check "a sample from the future is replaced"    new "$((now + 3600)).5"
exit $failed
