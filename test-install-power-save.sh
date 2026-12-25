#!/usr/bin/env bash
# Runs the real install-power-save.sh as "root" in a sandbox with its own copy of
# the user database; nothing on the host changes. Needs bwrap.
# Usage: bash test-install-power-save.sh
set -u
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch="$(dirname "$repo")/.$(basename "$repo")-scratch"
mkdir -p "$scratch" && box=$(mktemp -d "$scratch/install-power.XXXXXX") || exit 1
trap 'rm -rf "$box"' EXIT
fail=0
fresh() {
  rm -rf "${box:?}"/* && mkdir -p "$box/etc/systemd/system" "$box/etc/polkit-1/rules.d" "$box/bin" "$box/stub"
  cp /etc/nsswitch.conf /etc/login.defs "$box/etc/"
  printf 'root:x:0:0::/root:/bin/sh\nalice:x:1000:1000::/home/alice:/bin/sh\nbob:x:1001:1001::/home/bob:/bin/sh\n' > "$box/etc/passwd"
  printf 'root:x:0:\nalice:x:1000:\nbob:x:1001:\naudio:x:29:alice\n' > "$box/etc/group"
  printf 'root:*:1::::::\nalice:*:1::::::\nbob:*:1::::::\n' > "$box/etc/shadow"
  printf 'root:*::\nalice:!::\nbob:!::\naudio:*::alice\n' > "$box/etc/gshadow"
  printf '#!/bin/sh\necho "$*" >> /etc/systemctl.log\n' > "$box/stub/systemctl"
  login ''
}
login() { printf '#!/bin/sh\n[ -n "%s" ] && echo "%s"\n' "$1" "$1" > "$box/stub/logname"; chmod +x "$box"/stub/*; }
run() { # [NAME=value ...] -- [installer arguments]; no terminal, so a prompt cannot be answered
  local set=(); while [ "$1" != -- ]; do set+=(--setenv "${1%%=*}" "${1#*=}"); shift; done; shift
  out=$(bwrap --unshare-user --uid 0 --gid 0 --ro-bind / / --dev /dev --proc /proc --tmpfs /run --bind "$box/etc" /etc \
    --bind "$box/bin" /usr/local/bin --ro-bind "$box/stub/systemctl" /usr/bin/systemctl --ro-bind "$box/stub/logname" /usr/bin/logname \
    --clearenv --setenv PATH /usr/bin:/bin "${set[@]}" sh "$repo/install-power-save.sh" "$@" </dev/null 2>&1); code=$?
}
members() { sed -n 's/^power:[^:]*:[^:]*://p' "$box/etc/group"; }
check() { if eval "$2"; then echo "ok   - $1"; else echo "FAIL - $1 (exit $code, members '$(members)'): $out"; fail=1; fi; }

fresh; run SUDO_USER=alice --
check "sudo: adds the user who ran it"        '[ $code = 0 ] && [ "$(members)" = alice ]'
check "keeps the user in other groups"        'grep -qx "audio:x:29:alice" "$box/etc/group"'
check "installs the command, unit and rule"   'cmp -s "$repo/power-save.py" "$box/bin/power-save" && cmp -s "$repo/power-save@.service" "$box/etc/systemd/system/power-save@.service" && cmp -s "$repo/power-save.rules" "$box/etc/polkit-1/rules.d/50-power-save.rules"'
check "only root can change them"             '[ "$(stat -c %a "$box/bin/power-save" "$box/etc/systemd/system/power-save@.service" "$box/etc/polkit-1/rules.d/50-power-save.rules" | xargs)" = "755 644 644" ]'
check "reloads systemd"                       'grep -qx daemon-reload "$box/etc/systemctl.log"'
run SUDO_USER=alice --
check "running it again changes nothing"      '[ $code = 0 ] && [ "$(members)" = alice ]'
run SUDO_USER=bob --
check "a second user is added, not swapped"   '[ $code = 0 ] && [ "$(members)" = alice,bob ]'
fresh; login alice; run --
check "root shell: adds the logged-in user"   '[ $code = 0 ] && [ "$(members)" = alice ]'
fresh; login alice; run SUDO_USER=root --
check "sudo inside a root shell: same"        '[ $code = 0 ] && [ "$(members)" = alice ]'
fresh; run SUDO_USER=alice -- bob
check "a named user wins"                     '[ $code = 0 ] && [ "$(members)" = bob ]'
fresh; run --
check "no user found: fails, installs nothing" '[ $code != 0 ] && [ -z "$(ls "$box/bin")" ] && ! grep -q ^power: "$box/etc/group"'
fresh; run -- nosuchuser
check "unknown user: fails, installs nothing" '[ $code != 0 ] && [ -z "$(ls "$box/bin")" ]'
exit $fail
