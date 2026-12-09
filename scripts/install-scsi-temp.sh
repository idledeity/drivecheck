#!/usr/bin/env bash
# install-scsi-temp.sh
# Lets the drivecheck group read a SAS/SCSI drive's temperature with one
# LOG SENSE (backend drives/tools/scsi_temp.py) instead of `smartctl -A`'s
# ~14 commands. Run as your normal user; sudo is invoked where needed.
# Safe to re-run.
#
# Reading a log page needs root. sudo runs a fixed helper, not sg_logs
# itself: sg_logs also resets and writes log pages (--reset, --select), and
# a sudoers argument pattern can't keep those out (its * matches spaces, so
# "/dev/sd*" would also allow "/dev/sda --reset"). The helper takes one
# /dev/sd* name and always runs the same read-only page read.
#
# Without it, DriveCheck reads SAS temperatures with smartctl as before.

set -euo pipefail

HELPER=/usr/local/sbin/drivecheck-scsi-temp
SUDOERS_FILE=/etc/sudoers.d/drivecheck-scsi-temp

SG_LOGS="$(command -v sg_logs || true)"
if [ -z "$SG_LOGS" ]; then
  echo "sg_logs not found: install sg3-utils (e.g. 'sudo apt install sg3-utils') and re-run." >&2
  exit 1
fi

sudo groupadd -f drivecheck

HELPER_TMP="$(mktemp)"
cat > "$HELPER_TMP" <<EOF
#!/bin/sh
# Prints a SCSI drive's Temperature log page (0x0D) in binary: one LOG SENSE,
# no INQUIRY (-xx), no length probe (--maxlen), device opened read-only.
# Run through sudo by DriveCheck (drives/tools/scsi_temp.py).
[ "\$#" -eq 1 ] || { echo "usage: \$0 /dev/sdX" >&2; exit 2; }
case "\$1" in
  /dev/sd[a-z]|/dev/sd[a-z][a-z]|/dev/sd[a-z][a-z][a-z]) ;;
  *) echo "\$0: not a /dev/sd* device: \$1" >&2; exit 2 ;;
esac
[ -b "\$1" ] || { echo "\$0: not a block device: \$1" >&2; exit 2; }
exec $SG_LOGS --page=0xd --maxlen=64 -xx --readonly --raw "\$1"
EOF
sudo install -m 755 -o root -g root "$HELPER_TMP" "$HELPER"
rm -f "$HELPER_TMP"

# Run every vitals tick per drive: kept out of auth.log and the journal, as
# for smartctl (see setup-dev-env.sh). Refused attempts are still logged.
SUDOERS_TMP="$(mktemp)"
cat > "$SUDOERS_TMP" <<EOF
Cmnd_Alias DRIVECHECK_SCSI_TEMP = $HELPER
Defaults!DRIVECHECK_SCSI_TEMP !log_allowed, !pam_session
%drivecheck ALL=(root) NOPASSWD: DRIVECHECK_SCSI_TEMP
EOF
# Checked before it's installed: a broken file in sudoers.d disables sudo.
sudo visudo -cf "$SUDOERS_TMP"
sudo install -m 440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE"
rm -f "$SUDOERS_TMP"

echo "Installed $HELPER (sudo rule: $SUDOERS_FILE)."
echo "A running DriveCheck picks it up within 10 minutes; no restart needed."
