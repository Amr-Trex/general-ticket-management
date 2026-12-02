#!/usr/bin/env bash
set -euo pipefail

# Idempotent Ubuntu 24.04 server setup and hardening script for
# Pretix + Matcher + Caddy on Azure Standard_B2s (4 GB RAM).

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run this script with sudo: sudo bash scripts/setup-server.sh" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "[1/5] Updating apt cache and installing prerequisite packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  gnupg \
  lsb-release \
  fail2ban \
  unattended-upgrades \
  apt-listchanges

echo "[2/5] Installing Docker Engine and Docker Compose plugin (if missing)..."
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  if [[ ! -f /etc/apt/keyrings/docker.asc ]]; then
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
  fi

  # shellcheck source=/dev/null
  source /etc/os-release
  ARCH="$(dpkg --print-architecture)"
  CODENAME="${VERSION_CODENAME:-noble}"

  cat >/etc/apt/sources.list.d/docker.list <<EOF
deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${CODENAME} stable
EOF

  apt-get update -y
  apt-get install -y --no-install-recommends \
    docker-ce \
    docker-ce-cli \
    containerd.io \
    docker-buildx-plugin \
    docker-compose-plugin
else
  echo "Docker already installed: $(docker --version)"
  if ! docker compose version >/dev/null 2>&1; then
    apt-get install -y --no-install-recommends docker-compose-plugin
  fi
fi

systemctl enable --now docker

if [[ -n "${SUDO_USER:-}" ]] && id "${SUDO_USER}" >/dev/null 2>&1; then
  usermod -aG docker "${SUDO_USER}"
  echo "Added ${SUDO_USER} to the docker group (re-login required for non-sudo docker)."
fi

echo "[3/5] Enabling fail2ban and unattended-upgrades..."
systemctl enable --now fail2ban
dpkg-reconfigure -f noninteractive unattended-upgrades || true

echo "[4/5] Preparing project directories and permissions in ${PROJECT_DIR}..."
mkdir -p "${PROJECT_DIR}/data" "${PROJECT_DIR}/etc" "${PROJECT_DIR}/matcher_data"

# Pretix standalone runs as UID/GID 15371 inside the container
chown -R 15371:15371 "${PROJECT_DIR}/data" "${PROJECT_DIR}/etc"
# Matcher container runs as non-root UID/GID 10001
chown -R 10001:10001 "${PROJECT_DIR}/matcher_data"

if [[ -f "${PROJECT_DIR}/etc/pretix.cfg" ]]; then
  chown 15371:15371 "${PROJECT_DIR}/etc/pretix.cfg"
  chmod 0700 "${PROJECT_DIR}/etc/pretix.cfg"
else
  echo "WARNING: ${PROJECT_DIR}/etc/pretix.cfg not found yet."
  echo "         Copy etc/pretix.cfg.example -> etc/pretix.cfg, fill secrets, then run:"
  echo "         sudo chown 15371:15371 etc/pretix.cfg && sudo chmod 0700 etc/pretix.cfg"
fi

if [[ -f "${PROJECT_DIR}/.env" ]]; then
  chmod 0600 "${PROJECT_DIR}/.env"
else
  echo "WARNING: ${PROJECT_DIR}/.env not found yet."
  echo "         Copy .env.example -> .env, fill secrets, then run: chmod 0600 .env"
fi

echo "[5/5] Installing idempotent Pretix cron job (/etc/cron.d/pretix-cron)..."
cat >/etc/cron.d/pretix-cron <<'EOF'
# Run Pretix periodic background tasks every 15 minutes
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin
*/15 * * * * root docker exec pretix pretix cron >/dev/null 2>&1
EOF
chmod 0644 /etc/cron.d/pretix-cron

cat <<'CHECKLIST'

================================================================================
Server Setup Complete! Final Deployment Checklist:
================================================================================
1. Azure NSG Firewall:
   - Allow ONLY inbound TCP ports 22 (SSH, ideally restricted to your IP),
     80 (HTTP / ACME), and 443 (HTTPS). Block all other inbound ports (including
     5432, 6379, 8000).
2. Configure Secrets:
   - cp .env.example .env && nano .env && chmod 0600 .env
   - cp etc/pretix.cfg.example etc/pretix.cfg && nano etc/pretix.cfg
   - sudo chown 15371:15371 etc/pretix.cfg && sudo chmod 0700 etc/pretix.cfg
   - Ensure POSTGRES_PASSWORD and REDIS_PASSWORD match in BOTH .env and etc/pretix.cfg!
3. Start the Stack:
   - docker compose up -d --build
4. Initialize Pretix (first run):
   - Visit https://<DOMAIN>/control/ (default login: admin@localhost / admin -> change immediately!)
   - Create Organizer & Event, set Currency = PKR, Timezone = Asia/Karachi
   - Add checkout questions with identifiers PAYMENT_TID and SENDER_NAME
   - Configure Webhook URL:
     http://matcher:8000/internal/webhook/pretix?secret=<PRETIX_WEBHOOK_SECRET>
================================================================================
CHECKLIST
