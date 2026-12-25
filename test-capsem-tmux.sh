#!/usr/bin/env bash
# Checks capsem/capsem-tmux and its lines in .tmux.conf.local with a stand-in
# capsem on a private tmux server; no VM is started. Usage: bash test-capsem-tmux.sh
set -u
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch="$(dirname "$repo")/.$(basename "$repo")-scratch"
mkdir -p "$scratch" && b=$(mktemp -d "$scratch/capsem.XXXXXX") || exit 1
me=$repo/capsem/capsem-tmux real_tmux=$(command -v tmux)
t() { env -u TMUX "$real_tmux" -S "$b/s" "$@"; }
trap 't kill-server 2>/dev/null; rm -rf "$b"' EXIT
mkdir -p "$b/bin" "$b/logbin" "$b/my proj;x" "$b/capsem"
export CAPSEM_HOME=$b/state; st=$b/state/tmux
printf '#!/bin/sh\n' > "$b/bin/bindfs"; chmod +x "$b/bin/bindfs"
cat > "$b/bin/capsem" <<'S'
#!/bin/sh
b=$(dirname "$(dirname "$0")"); echo "$*" >> "$b/calls"
case $1 in
  list) [ ! -e "$b/down" ] || { echo "service down" >&2; exit 1; }
        cat "$b/list" ;;
  create) [ -e "$b/nohelper" ] || [ ! -e "$b/state/tmux/pending/$3" ] || { cp "$b/state/tmux/pending/$3" "$b/record" && mv "$b/state/tmux/pending/$3" "$b/state/tmux/cccccccc-3"; }
          [ ! -e "$b/nocreate" ] || { echo "Error: no image" >&2; exit 1; }
          printf '%s %-12s Running 12 GB     4      0m\n' cccccccc-3 "$3" >> "$b/list" ;;
  delete) if [ -e "$b/busy" ]; then rm "$b/busy"; echo "Error: Operation not permitted" >&2; exit 1; fi ;;
  shell) echo "IN $2"; exec sleep 60 ;;
esac
S
printf '#!/bin/sh\nfor a; do printf "%%s\\n" "$a"; done >> "%s/menu"\n' "$b" > "$b/logbin/tmux"
chmod +x "$b/bin/capsem" "$b/logbin/tmux"
head="ID                   NAME         STATUS     RAM      CPUs   UPTIME    "
vms() { printf '%s\n' "$head" "aaaaaaaa-1 web-fix    Running 12 GB     4      1h 5m" "bbbbbbbb-2 old_one    Stopped 2 GB     2      -" > "$b/list"; }
fail=0
check() { if eval "$2"; then echo "ok   - $1"; else echo "FAIL - $1"; fail=1; fi; }
until_ok() { for _ in $(seq 40); do eval "$1" 2>/dev/null && return 0; sleep 0.1; done; return 1; }
PATH=$b/bin:$PATH; export PATH
menu() { rm -f "$b/menu"; PATH=$b/logbin:$PATH sh "$me" "$@"; }

vms; check "status counts running VMs only"   '[ "$(sh "$me" status)" = " vm:1" ]'
echo "No sessions." > "$b/list"; check "status is empty with no VM" '[ -z "$(sh "$me" status)" ]'
touch "$b/down"; check "status is empty when the service is down" '[ -z "$(sh "$me" status 2>&1)" ]'
menu menu /dev/pts/9 %1; check "menu says why when the service is down" 'grep -q "service down" "$b/menu"'; rm "$b/down"
check "status is empty without capsem"        '[ -z "$(PATH=/usr/bin:/bin CAPSEM=nosuchcmd sh "$me" status 2>&1)" ]'

vms; menu menu /dev/pts/9 %1
check "menu offers new agent VMs"             'grep -q "new claude-code %1" "$b/menu" && grep -q "new codex-cli %1" "$b/menu"'
check "menu lists running and stopped VMs"    'grep -q "web-fix" "$b/menu" && grep -q "old_one.*stopped" "$b/menu" && grep -q "attach bbbbbbbb-2" "$b/menu"'
menu delete-menu /dev/pts/9
check "deleting asks first"                   'grep -q "confirm-before.*web-fix.*delete aaaaaaaa-1" "$b/menu"'
printf '%s\n' "$head" "dddddddd-4              Running 12 GB     4      1m" 'eeeeeeee-5 x#(touch${IFS}'"$b"'/pwned) Running 12 GB 4 1m' > "$b/list"; menu menu /dev/pts/9 %1
check "an unnamed VM is listed by its ID"     'grep -q "^dddddddd " "$b/menu" && grep -q "attach dddddddd-4" "$b/menu"'
check "an unsafe name never reaches tmux"     '! grep -q "touch" "$b/menu" && ! grep -q "eeeeeeee" "$b/menu"'

printf '%s\n' "$head" "ffffffff-6 small      Running 512 MB     4      1m" "99999999-7 -foo       Running 2 GB     4      1m" > "$b/list"; menu menu /dev/pts/9 %1
check "a small VM is listed, a name like an option by its ID" 'grep -q "^small " "$b/menu" && grep -q "^99999999 " "$b/menu" && ! grep -q "^-foo" "$b/menu"'
mkdir -p "$st"; touch "$st/aaaaaaaa-1" "$b/busy"; menu delete aaaaaaaa-1 /dev/pts/9
check "deleting tries again while the folder is unmounted" 'grep -q "VM deleted" "$b/menu" && [ ! -e "$st/aaaaaaaa-1" ]'

vms; t -f /dev/null new-session -d -s x -x 100 -y 20 -c "$b/my proj;x" "sleep 60"
pane=$(t display -p -t x '#{pane_id}')
t new-window -t x -n new "sh '$me' new claude-code $pane"
check "new VM suggests the folder's name"     'until_ok "t capture-pane -p -t x:new | grep -q \"\\[my-proj-x\\]\""'
t send-keys -t x:new 'bad name' Enter; t send-keys -t x:new Enter
check "a bad name is asked again, then Enter takes the suggestion" 'until_ok "grep -q \"^create -n my-proj-x --image claude-code sh -c .* claude$\" \"$b/calls\""'
check "the agent starts in the mounted folder" 'grep -q "cd \"/workspace/\$1\".* my-proj-x claude$" "$b/calls" && [ "$(head -n 2 "$b/record")" = "$b/my proj;x
my-proj-x" ]'
check "the new VM opens in that window"       'until_ok "t list-windows -t x -F \"#{window_name} #{@capsem_vm}\" | grep -qx \"vm:my-proj-x cccccccc-3\""'
t new-window -t x -n old "sh '$me' attach bbbbbbbb-2"
check "a stopped VM is started, then opened"  'until_ok "grep -q \"^shell bbbbbbbb-2$\" \"$b/calls\"" && grep -q "^resume bbbbbbbb-2$" "$b/calls"'
t new-window -t x -n run "sh '$me' attach aaaaaaaa-1"
check "a running VM is only opened"           'until_ok "grep -q \"^shell aaaaaaaa-1$\" \"$b/calls\"" && ! grep -q "^resume aaaaaaaa-1$" "$b/calls"'
until_ok 't list-windows -t x -F "#{@capsem_vm}" | grep -qx aaaaaaaa-1'
win=$(t list-windows -t x -F '#{@capsem_vm} #{window_id}' | sed -n 's/^aaaaaaaa-1 //p')
printf '#!/bin/sh\n[ "$1" = list-windows ] && exec "%s" -S "%s/s" "$@"\nfor a; do printf "%%s\\n" "$a"; done >> "%s/menu"\n' "$real_tmux" "$b" "$b" > "$b/logbin/tmux"
menu menu /dev/pts/9 %1
check "an open VM is switched to, not opened twice" 'grep -qx "switch-client -t $win" "$b/menu" && ! grep -q "attach aaaaaaaa-1" "$b/menu"'
touch "$b/nohelper"; t new-window -t x -n nohelp "sh '$me' new dev $pane"; until_ok 't capture-pane -p -t x:nohelp | grep -q "\["'; t send-keys -t x:nohelp q Enter
check "it says so when the folder was not mounted" 'until_ok "t capture-pane -p -t x:nohelp | grep -q \"not mounted\"" && [ ! -e "$st/pending/q" ]'; rm "$b/nohelper"
HOME=$b t new-window -t x -n home -c "$b" -e HOME="$b" "sh '$me' new dev \$TMUX_PANE"
check "the home folder is refused"            'until_ok "t capture-pane -p -t x:home | grep -q \"project folder\""'
t new-window -t x -n nopane "sh '$me' new dev %999"
check "a closed pane stops it"                'until_ok "t capture-pane -p -t x:nopane | grep -q \"Press Enter\"" && ! t capture-pane -p -t x:nopane | grep -q "Name \["'
# a Mac: no timeout, no bindfs, and wc pads its number
mkdir -p "$b/mac"; printf '#!/bin/sh\necho Darwin\n' > "$b/mac/uname"; printf '#!/bin/sh\nexit 127\n' > "$b/mac/timeout"; cp "$b/mac/timeout" "$b/mac/bindfs"
printf '#!/bin/sh\necho "       $(/usr/bin/wc "$@")"\n' > "$b/mac/wc"; chmod +x "$b/mac/"*; vms
check "macos: status and menu work"           '[ "$(PATH=$b/mac:$PATH sh "$me" status)" = " vm:1" ] && (PATH=$b/mac:$PATH; menu menu /dev/pts/9 %1; grep -q "web-fix" "$b/menu")'
t new-window -t x -n mac "PATH='$b/mac:$PATH' sh '$me' new claude-code $pane"; until_ok 't capture-pane -p -t x:mac | grep -q "\["'
check "macos: says the folder is not mounted" 't capture-pane -p -t x:mac | grep -q "only on Linux"'; t send-keys -t x:mac macvm Enter
check "macos: the VM starts without it"       'until_ok "grep -q \"^create -n macvm --image claude-code$\" \"$b/calls\"" && until_ok "t list-windows -t x -F \"#{window_name}\" | grep -qx vm:macvm" && [ ! -e "$st/pending/macvm" ]'
nl="$b/two
lines"; mkdir "$nl"; t new-window -t x -n nl -c "$nl" "sh '$me' new dev \$TMUX_PANE"
check "a line break in the path is refused"   'until_ok "t capture-pane -p -t x:nl | grep -q \"Press Enter\"" && ! t capture-pane -p -t x:nl | grep -q "Name \["'
printf '%s\n' /other other $$ > "$st/pending/taken"; t new-window -t x -n taken "sh '$me' new dev $pane"; until_ok 't capture-pane -p -t x:taken | grep -q "\["'; t send-keys -t x:taken taken Enter
check "a name being created elsewhere is refused" 'until_ok "t capture-pane -p -t x:taken | grep -q \"being created\"" && grep -qx /other "$st/pending/taken"'; rm -f "$st/pending/taken"
printf '%s\n' "$b/app" app > "$st/bbbbbbbb-2"; rm "$b/calls"; t new-window -t x -n nomount "sh '$me' attach bbbbbbbb-2"
check "opening a VM whose folder is missing says so" 'until_ok "t capture-pane -p -t x:nomount | grep -q \"not mounted\"" && ! grep -q "^shell" "$b/calls"'; rm "$st/bbbbbbbb-2"
touch "$b/nocreate"; t new-window -t x -n bad "sh '$me' new codex-cli $pane"; until_ok 't capture-pane -p -t x:bad | grep -q "\["'; t send-keys -t x:bad z Enter
check "a failure stays readable"              'until_ok "t capture-pane -p -t x:bad | grep -q \"no image\"" && t capture-pane -p -t x:bad | grep -q "Enter"'

# The mount helper, with a stand-in for capsem-process and the real bindfs
if real=$(PATH=${BINDFS_DIR:-/usr/bin}:/usr/bin command -v bindfs); then
  rm "$b/bin/bindfs"; [ "$real" = /usr/bin/bindfs ] || ln -s "$real" "$b/bin/bindfs"
  cat > "$b/proc" <<'S'
#!/bin/sh
while [ $# -gt 0 ]; do [ "$1" != --session-dir ] || d=$2; shift; done
cd "$d/guest/workspace/app" 2>/dev/null || { ls -A "$d/guest/workspace" > "$d/none"; exit 0; }
echo "$PPID" > "$d/ppid"; grep CapEff /proc/self/status > "$d/cap"
echo vm > made; rm old; : > "$d/ready"; while [ ! -e "$d/stop" ]; do sleep 0.1; done
S
  chmod +x "$b/proc"; app="$b/app, dir "; mkdir -p "$app" "$b/app, dir" "$st/pending"; echo old > "$app/old"; echo keep > "$app/keep"
  run() { mkdir -p "$b/vm/$2/guest/workspace"; CAPSEM_PROCESS=$b/proc bash "$repo/capsem/capsem-process-mount" --vm-name "$1" --id "$2" --session-dir "$b/vm/$2"; }
  m=$b/vm/id-1/guest/workspace/app
  printf '%s\n' "$app" app $$ > "$st/pending/one"
  run one id-1 & pid=$!
  check "the VM process has the real folder"  'until_ok "[ -e \"$b/vm/id-1/ready\" ]" && [ "$(cat "$app/made")" = vm ] && [ ! -e "$app/old" ]'
  check "it keeps its parent and no privileges" '[ "$(cat "$b/vm/id-1/ppid")" = "$pid" ] && grep -q "0000000000000000" "$b/vm/id-1/cap"'
  check "capsem itself can chmod but not delete" 'chmod 600 "$m/keep" && ! rm -rf "$m/keep" 2>/dev/null && [ -e "$app/keep" ]'
  touch "$b/vm/id-1/stop"; wait $pid
  check "the mount goes away with the VM"     'until_ok "! mountpoint -q \"$m\""'
  rm -rf "$b/vm/id-1/ready" "$b/vm/id-1/stop"; echo old > "$app/old"; run other id-1 & pid=$!
  check "a restart mounts it again"           'until_ok "[ -e \"$b/vm/id-1/ready\" ]"'
  touch "$b/vm/id-1/stop"; wait $pid; until_ok '! mountpoint -q "$m"'
  rm -rf "$b/vm"; check "deleting the VM keeps the project" '[ "$(cat "$app/keep")" = keep ]'
  run one id-2
  check "a later VM of the same name gets no folder" '[ -e "$b/vm/id-2/none" ] && [ ! -s "$b/vm/id-2/none" ]'
  printf '%s\n' "$b/gone" app $$ > "$st/pending/two"
  sleep 0 & dead=$!; wait $dead; printf '%s\n' "$app" app $dead > "$st/pending/left"; run left id-4
  check "a record left by an interrupted menu is ignored" '[ -e "$b/vm/id-4/none" ] && [ ! -s "$b/vm/id-4/none" ]'
  printf '%s\n' "$app" app > "$st/id-5"; printf '%s\n' /other other $$ > "$st/pending/five"
  mkdir -p "$b/vm/id-5"; echo old > "$app/old"; run five id-5 & pid=$!; until_ok '[ -e "$b/vm/id-5/ready" ]'
  check "a VM keeps its own record"           'head -n 1 "$st/id-5" | grep -qxF "$app"'; touch "$b/vm/id-5/stop"; wait $pid
  ln -s "$app" "$b/link"; printf '%s\n' "$b/link" app > "$st/id-6"
  check "a project replaced by a link stops the start" '! run six id-6 2>/dev/null'
  mkdir -p "$b/vm/id-7/guest/workspace"; echo old > "$app/old"; printf '%s\n' "$app" app $$ > "$st/pending/--id"
  CAPSEM_PROCESS=$b/proc bash "$repo/capsem/capsem-process-mount" --vm-name --id --id=id-7 --session-dir="$b/vm/id-7" --session-dir "$b/vm/id-7" & pid=$!
  check "--flag=value and odd names are understood" 'until_ok "[ -e \"$b/vm/id-7/ready\" ]"'; mkdir -p "$b/vm/id-7"; touch "$b/vm/id-7/stop"; wait $pid; until_ok '! grep -q "$b/vm" /proc/mounts'
  check "a missing project stops the start"   '! run two id-3 2>/dev/null'
else echo "skip - mount helper checks need bindfs"; fi

grep capsem-tmux "$repo/.tmux.conf.local" | grep '^bind' > "$b/conf"; t source-file "$b/conf"
check "prefix v opens the menu"               't list-keys -T prefix v | grep -q "capsem-tmux menu"'
check "the status line shows the count"       'grep -q "^tmux_conf_theme_status_right=.*capsem-tmux status" "$repo/.tmux.conf.local"'
exit $fail
