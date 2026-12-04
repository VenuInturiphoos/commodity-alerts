#!/usr/bin/env bash
# Ready-to-run Ubuntu 22.04/24.04 VPS setup script for commodityAnalysis.
# Installs Python venv, systemd services, and optional Caddy HTTPS (sslip.io) for Web Portal control.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/VenuInturiphoos/commodity-alerts/main/deploy/setup_vps.sh -o setup_vps.sh
#   sudo bash setup_vps.sh

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/commodity-trader}"
APP_USER="${APP_USER:-trader}"
REPO_URL="${REPO_URL:-$(git config --get remote.origin.url 2>/dev/null || echo 'https://github.com/VenuInturiphoos/commodity-alerts.git')}"
BRANCH="${BRANCH:-main}"
ENABLE_HTTPS_API="${ENABLE_HTTPS_API:-true}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (e.g. sudo bash setup_vps.sh)."
  exit 1
fi

echo "=== 1. Installing system dependencies ==="
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git curl ca-certificates openssl

if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --shell /bin/bash "${APP_USER}"
  echo "Created service user: ${APP_USER}"
fi

echo "=== 2. Cloning or updating repository in ${APP_DIR} ==="
if [[ ! -d "${APP_DIR}/.git" ]]; then
  git clone --branch "${BRANCH}" "${REPO_URL}" "${APP_DIR}"
else
  git -C "${APP_DIR}" pull --ff-only origin "${BRANCH}" || true
fi

mkdir -p "${APP_DIR}/logs"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

echo "=== 3. Creating Python virtual environment & installing dependencies ==="
sudo -u "${APP_USER}" bash -c "
  cd '${APP_DIR}'
  python3 -m venv venv
  ./venv/bin/pip install --upgrade pip -q
  ./venv/bin/pip install -r requirements.txt -q
"

echo "=== 4. Preparing .env configuration ==="
ENV_FILE="${APP_DIR}/.env"
if [[ ! -f "${ENV_FILE}" ]]; then
  RAND_TOKEN="$(openssl rand -hex 24)"
  cat > "${ENV_FILE}" <<EOF
# Cloud VPS Runtime Environment
DAEMON_MODE=cloud
DAEMON_CONTROL_TOKEN=${RAND_TOKEN}
DHAN_CLIENT_ID=
DHAN_ACCESS_TOKEN=
DHAN_AUTOPILOT_ENABLED=false
FOCUS_COMMODITIES_ONLY=true
ENABLE_EQUITY_SCANNER=true
SENDER_EMAIL=
SENDER_PASSWORD=
SUPABASE_URL=https://cohupetijvykzmeliubg.supabase.co
SUPABASE_SERVICE_ROLE_KEY=
EOF
  chown "${APP_USER}:${APP_USER}" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Created ${ENV_FILE}. IMPORTANT: Fill in Dhan, Email, and Supabase Service Role Key before enabling live autopilot!"
else
  if ! grep -q '^DAEMON_MODE=' "${ENV_FILE}"; then
    echo "DAEMON_MODE=cloud" >> "${ENV_FILE}"
  fi
  if ! grep -q '^DAEMON_CONTROL_TOKEN=' "${ENV_FILE}"; then
    echo "DAEMON_CONTROL_TOKEN=$(openssl rand -hex 24)" >> "${ENV_FILE}"
  fi
fi

# Allow trader service user to restart itself cleanly via daemon_api if needed
cat > "/etc/sudoers.d/${APP_USER}-systemd" <<EOF
${APP_USER} ALL=(root) NOPASSWD: /bin/systemctl restart commodity-trader
EOF
chmod 440 "/etc/sudoers.d/${APP_USER}-systemd"

echo "=== 5. Installing systemd services ==="
cp "${APP_DIR}/deploy/commodity-trader.service" /etc/systemd/system/commodity-trader.service
cp "${APP_DIR}/deploy/commodity-trader-api.service" /etc/systemd/system/commodity-trader-api.service

sed -i "s|User=trader|User=${APP_USER}|g; s|Group=trader|Group=${APP_USER}|g; s|/opt/commodity-trader|${APP_DIR}|g" \
  /etc/systemd/system/commodity-trader.service /etc/systemd/system/commodity-trader-api.service

systemctl daemon-reload
systemctl enable commodity-trader.service commodity-trader-api.service
systemctl restart commodity-trader.service commodity-trader-api.service

PUBLIC_IP="$(curl -fsS https://api.ipify.org || echo 'UNKNOWN')"
API_URL="http://127.0.0.1:8765"

if [[ "${ENABLE_HTTPS_API}" == "true" && "${PUBLIC_IP}" != "UNKNOWN" ]]; then
  echo "=== 6. Installing Caddy for automatic HTTPS Web Portal API (${PUBLIC_IP}.sslip.io) ==="
  apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg --yes
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  apt-get update -qq && apt-get install -y -qq caddy
  cat > /etc/caddy/Caddyfile <<EOF
${PUBLIC_IP}.sslip.io {
    reverse_proxy 127.0.0.1:8765
}
EOF
  systemctl enable caddy
  systemctl restart caddy
  API_URL="https://${PUBLIC_IP}.sslip.io"
fi

echo ""
echo "=================================================================="
echo "  CLOUD VPS DAEMON DEPLOYED"
echo "=================================================================="
echo "  Public Static IP (Whitelist in DhanHQ): ${PUBLIC_IP}"
echo "  Direct Web Portal API URL:              ${API_URL}"
echo "  Env File Path:                          ${ENV_FILE}"
echo "  Logs:                                   journalctl -u commodity-trader -f"
echo ""
echo "  Next steps:"
echo "   1. Whitelist ${PUBLIC_IP} in DhanHQ -> Profile -> DhanHQ Trading APIs -> Static IP."
echo "   2. Edit ${ENV_FILE} with your DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN, SENDER_EMAIL, SUPABASE_SERVICE_ROLE_KEY."
echo "   3. Configure Git push credentials for ${APP_USER} (deploy SSH key or PAT) in ${APP_DIR}."
echo "   4. Restart daemon: sudo systemctl restart commodity-trader"
echo "   5. On your MacBook, run: bash deploy/toggle_mac_daemon.sh stop"
echo "=================================================================="
