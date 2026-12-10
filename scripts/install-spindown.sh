#!/usr/bin/env bash
# install-spindown.sh
# Lets the drivecheck group spin down an idle drive and detach it so it can be
# pulled, and bring it back (backend drives/spindown.py). Run as your normal
# user; sudo is invoked where needed. Safe to re-run; run it again after an
# update changes scripts/drivecheck-spindown.
#
# sudo runs a fixed root-owned copy of scripts/drivecheck-spindown, which
# takes only a sd* name or a SCSI address and refuses a disk in use.

set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/drivecheck-spindown"
HELPER=/usr/local/sbin/drivecheck-spindown
SUDOERS_FILE=/etc/sudoers.d/drivecheck-spindown

sudo groupadd -f drivecheck
sudo install -m 755 -o root -g root "$SOURCE" "$HELPER"

# Rare and consequential, so (unlike smartctl's) these runs stay in the log.
SUDOERS_TMP="$(mktemp)"
echo "%drivecheck ALL=(root) NOPASSWD: $HELPER" > "$SUDOERS_TMP"
# Checked before it's installed: a broken file in sudoers.d disables sudo.
sudo visudo -cf "$SUDOERS_TMP"
sudo install -m 440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE"
rm -f "$SUDOERS_TMP"

echo "Installed $HELPER (sudo rule: $SUDOERS_FILE). No restart needed."
