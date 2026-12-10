#!/usr/bin/env bash
# setup-dev-env.sh
# Dev environment setup for drivecheck on Debian/Ubuntu (apt-based).
# Run from within a clone of this repo, as your normal user (not root) —
# sudo will be invoked where needed.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== [1/8] System packages ==="
sudo apt update
sudo apt install -y \
  python3 python3-pip python3-venv \
  smartmontools \
  sg3-utils \
  e2fsprogs \
  openssl \
  git \
  curl

echo ""
echo "=== [2/8] Node.js 22 (LTS) via NodeSource ==="
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
node --version
npm --version

echo ""
echo "=== [3/8] Python venv + backend deps ==="
python3 -m venv "$REPO_DIR/backend/.venv"
"$REPO_DIR/backend/.venv/bin/pip" install --upgrade pip
"$REPO_DIR/backend/.venv/bin/pip" install flask pyyaml ruamel.yaml pytest pytest-cov

echo ""
echo "=== [4/8] Frontend dependencies ==="
cd "$REPO_DIR/frontend"
npm install

echo ""
echo "=== [5/8] Passwordless sudo for smartctl (drivecheck group) ==="
# The backend shells out to `sudo smartctl` to read SMART data; without this
# rule it would hang waiting for a password when invoked by the Flask server.
# Granted to a group rather than this user directly so the same rule covers
# a dedicated service account when running drivecheck as a daemon.
# The rule names the smartctl sudo itself finds, which is /usr/local/sbin's
# ahead of the package's when smartmontools was also built from source.
SMARTCTL_PATH="$(sudo sh -c 'command -v smartctl')"
SMARTCTL_VERSION="$(sudo "$SMARTCTL_PATH" --version | sed -n 's/^smartctl \([0-9.]*\).*/\1/p')"
if [ "$(printf '%s\n' 7.4 "$SMARTCTL_VERSION" | sort -V | head -1)" != 7.4 ]; then
  echo "WARNING: $SMARTCTL_PATH is smartctl $SMARTCTL_VERSION; DriveCheck needs 7.4 or newer"
  echo "         (self-tests on SAS drives fail with older versions). Install a newer"
  echo "         smartmontools (backports, or built from source) and re-run this script."
fi
SUDOERS_FILE="/etc/sudoers.d/drivecheck-smartctl"
sudo groupadd -f drivecheck
sudo usermod -aG drivecheck "$(whoami)"
# The backend runs smartctl every few seconds per drive. sudo would log each
# run to auth.log and the journal: the command (log_allowed), plus the PAM
# session opening and closing (pam_session). That's three lines a run, all
# written to the system disk, so both are off for smartctl. Refused attempts
# are still logged (log_denied).
SUDOERS_TMP="$(mktemp)"
cat > "$SUDOERS_TMP" <<EOF
Cmnd_Alias DRIVECHECK_SMARTCTL = $SMARTCTL_PATH
Defaults!DRIVECHECK_SMARTCTL !log_allowed, !pam_session
%drivecheck ALL=(root) NOPASSWD: DRIVECHECK_SMARTCTL
EOF
# Checked before it's installed: a broken file in sudoers.d disables sudo.
sudo visudo -cf "$SUDOERS_TMP"
sudo install -m 440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE"
rm -f "$SUDOERS_TMP"

echo ""
echo "=== [6/8] Bay locate/fault LEDs (drivecheck group) ==="
"$REPO_DIR/scripts/install-bay-leds.sh"

echo ""
echo "=== [7/8] SAS temperature reads (drivecheck group) ==="
"$REPO_DIR/scripts/install-scsi-temp.sh"

echo ""
echo "=== [8/8] Spinning drives down for removal (drivecheck group) ==="
"$REPO_DIR/scripts/install-spindown.sh"

echo ""
echo "============================================"
echo " Setup complete."
echo ""
echo " Project:  $REPO_DIR"
echo ""
echo " You were added to the 'drivecheck' group — log out and back in"
echo " (or run 'newgrp drivecheck') for this to take effect."
echo ""
echo " To start the backend (Flask, port 4343):"
echo "   source $REPO_DIR/backend/.venv/bin/activate"
echo "   cd $REPO_DIR/backend && python app.py"
echo ""
echo " To start the Vite dev server (proxies /api to the backend):"
echo "   cd $REPO_DIR/frontend && npm run dev"
echo "   Then open http://<host-ip>:5173 in your browser"
echo "============================================"
