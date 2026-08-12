#!/usr/bin/env bash
#
# Provision the Deribit engine on a fresh Debian 13 / Ubuntu 24.04 box.
#
#     sudo ./deploy/install.sh
#
# Idempotent: safe to re-run to pick up a new checkout or dependency bump.
# It installs the control panel bound to loopback and leaves it in PAPER mode.
# It never enables live trading and never writes API credentials - those are
# entered through the panel, which stores them 0600 under state/.

set -euo pipefail

APP_USER="${APP_USER:-deribit}"
APP_DIR="${APP_DIR:-/opt/deribit-engine}"
SERVICE="deribit-panel"

log() { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root (sudo $0)"
[[ -f "$APP_DIR/run_webui.py" ]] || die "$APP_DIR does not look like the engine checkout (no run_webui.py)"

log "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-dev git curl logrotate

# Python floor: the code uses PEP 604/585 syntax and pydantic v2.
PYV=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' \
    || die "Python $PYV is too old; need >= 3.10"
log "Python $PYV OK"

log "Creating service user '$APP_USER'"
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    # System account: no login shell, no password, nothing to brute-force.
    useradd --system --create-home --home-dir "/home/$APP_USER" --shell /usr/sbin/nologin "$APP_USER"
else
    echo "    already exists, leaving it alone"
fi

log "Building virtualenv"
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

log "Preparing runtime directories"
mkdir -p "$APP_DIR/state" "$APP_DIR/logs"
# Ownership has to be settled before the test run below: pytest writes its
# cache into the checkout, and it runs as $APP_USER.
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
# state/ holds credentials.json and per-bot books - owner-only.
chmod 700 "$APP_DIR/state"

log "Running the test suite"
# Deliberately gating on this: it is also how we confirm the distro's Python
# actually runs this code, rather than assuming it does.
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements-dev.txt"
if ! (cd "$APP_DIR" && sudo -u "$APP_USER" "$APP_DIR/.venv/bin/python" -m pytest -q); then
    die "tests failed on this machine - stopping before installing the service"
fi
# pip ran as root above; hand any new files back.
chown -R "$APP_USER:$APP_USER" "$APP_DIR/.venv"

log "Installing systemd unit"
install -m 0644 "$APP_DIR/deploy/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable "$SERVICE"
systemctl restart "$SERVICE"

log "Installing logrotate config"
install -m 0644 "$APP_DIR/deploy/logrotate.conf" "/etc/logrotate.d/deribit-engine"
logrotate --debug /etc/logrotate.d/deribit-engine >/dev/null && echo "    config parses OK"

log "Firewall"
if command -v ufw >/dev/null 2>&1; then
    # Only SSH. The panel is loopback-only and reached through an SSH tunnel,
    # so port 8787 is deliberately never opened.
    ufw allow OpenSSH >/dev/null 2>&1 || ufw allow 22/tcp >/dev/null 2>&1 || true
    ufw --force enable >/dev/null 2>&1 || true
    echo "    ufw enabled, SSH only"
else
    echo "    ufw not installed - skipping (install it or configure nftables yourself)"
fi

log "Verifying"
sleep 3
systemctl is-active --quiet "$SERVICE" || {
    journalctl -u "$SERVICE" -n 30 --no-pager
    die "service failed to start"
}
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/ || true)
[[ "$code" == "200" ]] || { journalctl -u "$SERVICE" -n 30 --no-pager; die "panel not answering (HTTP $code)"; }

cat <<EOF

  Control panel is running on 127.0.0.1:8787 in PAPER mode.

  It is NOT reachable from the internet, by design - it has no authentication
  and can start live trading. Reach it from your own machine with:

      ssh -L 8787:127.0.0.1:8787 <user>@<this-server>

  then open http://127.0.0.1:8787

  Logs:    journalctl -u $SERVICE -f
  Restart: systemctl restart $SERVICE

EOF
