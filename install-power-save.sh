#!/bin/sh
# Installs the power-save command, its root service and the polkit rule that lets
# the power group start it without a password. Creates the group and adds the
# person who runs this, or USER. Asks nothing. Usage: sudo ./install-power-save.sh [USER]
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin # a root shell from su may lack /usr/sbin
umask 022
[ "$(id -u)" = 0 ] || { echo "Run with sudo: sudo $0" >&2; exit 1; }
src=$(cd "$(dirname "$0")" && pwd)

# The person behind sudo, or behind a root shell (logname), but never root.
user=
for candidate in "${1:-}" "${SUDO_USER:-}" "$(logname 2>/dev/null || true)"; do
  if [ -n "$candidate" ] && [ "$candidate" != root ]; then user=$candidate; break; fi
done
[ -n "$user" ] || { echo "Cannot tell which user to add. Name one: $0 USER" >&2; exit 1; }
id -- "$user" >/dev/null || exit 1

install -o root -g root -m 0755 "$src/power-save.py" /usr/local/bin/power-save
install -o root -g root -m 0644 "$src/power-save@.service" /etc/systemd/system/power-save@.service
install -o root -g root -m 0644 "$src/power-save.rules" /etc/polkit-1/rules.d/50-power-save.rules
groupadd --system --force power
usermod -aG power -- "$user"
systemctl daemon-reload
id -nG -- "$user" | tr ' ' '\n' | grep -qx power || { echo "Failed to add $user to the power group" >&2; exit 1; }
echo "Installed. Run without sudo: power-save status|perf|balanced|save|detach|attach"
echo "Allowed users: $(getent group power | cut -d: -f4)"
