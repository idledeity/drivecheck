#!/usr/bin/env bash
# install-bay-leds.sh
# Lets the drivecheck group turn bay locate/fault LEDs on and off, without
# sudo (backend drives/bay_leds.py). Run as your normal user; sudo is invoked
# where needed. Safe to re-run.
#
# The kernel's SES driver gives each enclosure slot `locate` and `fault`
# files, root's alone. A udev rule hands those two files (nothing else) to
# the drivecheck group each time an enclosure appears, at boot or on a
# rescan. The rule fires before the driver has added the slots, so the
# script it runs waits for them.

set -euo pipefail

HELPER=/usr/local/sbin/drivecheck-bay-leds
RULE=/etc/udev/rules.d/90-drivecheck-bay-leds.rules

sudo groupadd -f drivecheck

HELPER_TMP="$(mktemp)"
cat > "$HELPER_TMP" <<'EOF'
#!/bin/sh
# Run by udev (90-drivecheck-bay-leds.rules) with an enclosure's sysfs path:
# gives its slots' locate and fault files to the drivecheck group.
dir="$1"
case "$dir" in /sys/devices/*) ;; *) exit 1 ;; esac
[ -d "$dir" ] || exit 1
# The slots appear a moment after the enclosure itself.
i=0
while [ $i -lt 20 ] && ! ls "$dir"/*/locate >/dev/null 2>&1; do
  sleep 0.5; i=$((i + 1))
done
sleep 0.5
for f in "$dir"/*/locate "$dir"/*/fault; do
  [ -f "$f" ] || continue
  chgrp drivecheck "$f" && chmod 0664 "$f"
done
exit 0
EOF
sudo install -m 755 -o root -g root "$HELPER_TMP" "$HELPER"
rm -f "$HELPER_TMP"

echo "SUBSYSTEM==\"enclosure\", ACTION==\"add\", RUN+=\"$HELPER /sys%p\"" \
  | sudo tee "$RULE" >/dev/null
sudo chmod 644 "$RULE"
sudo udevadm control --reload

# Apply now to enclosures already present (the rule covers later ones).
found=0
for enc in /sys/class/enclosure/*; do
  [ -e "$enc" ] || continue
  found=1
  sudo "$HELPER" "$(readlink -f "$enc")"
done

if [ "$found" = 1 ]; then
  echo "Bay LEDs enabled for:"
  for enc in /sys/class/enclosure/*; do
    echo "  $(basename "$enc"): $(ls -d "$enc"/*/locate 2>/dev/null | wc -l) slots"
  done
else
  echo "No SES enclosures right now; the rule will set up any that appear."
fi
id -nG | grep -qw drivecheck || echo "You aren't in the drivecheck group yet: log out and back in (or run the backend as a member)."
