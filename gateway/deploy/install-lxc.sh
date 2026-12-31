#!/usr/bin/env bash
# One-command installer for XingYu Gateway inside a Debian/Ubuntu Proxmox VE LXC
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATEWAY_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PORT="${WATCHBOT_PORT:-18765}"
ENV_FILE="${GATEWAY_DIR}/.env"
if [ -z "${WATCHBOT_FORWARDED_ALLOW_IPS:-}" ] && [ -f "${ENV_FILE}" ]; then
  _env_fwd="$(grep -E '^\s*WATCHBOT_FORWARDED_ALLOW_IPS\s*=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'"'' || true)"
  if [ -n "${_env_fwd}" ]; then
    WATCHBOT_FORWARDED_ALLOW_IPS="${_env_fwd}"
  fi
fi
FORWARDED_ALLOW_IPS="${WATCHBOT_FORWARDED_ALLOW_IPS:-127.0.0.1}"
SERVICE_NAME="watchbot"

echo "[XingYu] Installing into ${GATEWAY_DIR} (port ${PORT})..."

if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip
fi

cd "${GATEWAY_DIR}"
# The Gateway needs Python 3.11. A virtual environment has the version of the Python that made it, so an older system
# (Ubuntu 22.04 has 3.10) gets a Python of its own inside this folder; the system's Python stays as it is.
new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; }
# When making it was interrupted, it has no pip yet, and it is made again.
if ! new_enough .venv/bin/python || ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
  rm -rf .venv
  if new_enough python3; then
    python3 -m venv .venv
  else
    echo "[XingYu] XingYu needs Python 3.11 or later, and this system has $(python3 --version). Downloading Python 3.11 into this folder (about 30 MB)..."
    rm -rf .uv
    python3 -m venv .uv
    .uv/bin/pip install --quiet --upgrade pip uv
    UV_PYTHON_INSTALL_DIR="${GATEWAY_DIR}/.python" .uv/bin/uv venv --quiet --seed --managed-python --python 3.11 .venv
    rm -rf .uv
  fi
fi

.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt

mkdir -p "${GATEWAY_DIR}/data"
# API keys, conversations and memories: not for the other users of this computer. A folder from another computer can refuse it.
chmod 700 "${GATEWAY_DIR}/data" || echo "[XingYu] The permissions of ${GATEWAY_DIR}/data could not be changed. Other users of this computer may be able to read the API keys in it."

# R9: On fresh headless LXC installs with no token configured yet, generate a 32-char
# WATCHBOT_ACCESS_TOKEN into gateway/.env (chmod 600) so LAN/remote login works immediately.
GENERATED_TOKEN=""
ENV_FILE="${GATEWAY_DIR}/.env"
if [ ! -f "${GATEWAY_DIR}/data/runtime_config.json" ]; then
  if [ ! -f "${ENV_FILE}" ] || ! grep -Eq '^\s*WATCHBOT_ACCESS_TOKEN\s*=\s*[^[:space:]#]+' "${ENV_FILE}"; then
    GENERATED_TOKEN="$("${GATEWAY_DIR}/.venv/bin/python" -c "import secrets; print(secrets.token_urlsafe(24))")"
    touch "${ENV_FILE}"
    chmod 600 "${ENV_FILE}" || true
    echo "" >> "${ENV_FILE}"
    echo "WATCHBOT_ACCESS_TOKEN=${GENERATED_TOKEN}" >> "${ENV_FILE}"
  fi
fi
if [ -f "${ENV_FILE}" ]; then chmod 600 "${ENV_FILE}" || true; fi  # one that somebody made by hand can hold keys too

cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=XingYu Voice & 2.5D Avatar Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${GATEWAY_DIR}
EnvironmentFile=-${ENV_FILE}
Environment=TZ=Asia/Taipei
Environment=PYTHONUNBUFFERED=1
ExecStart=${GATEWAY_DIR}/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS}
Restart=always
RestartSec=3
UMask=0077

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"

IP_ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo ""
echo "====================================================="
echo "  XingYu Gateway systemd service is RUNNING!"
echo "  LAN Web Console : http://${IP_ADDR:-<LXC_IP>}:${PORT}"
echo "  LAN Watch WS    : ws://${IP_ADDR:-<LXC_IP>}:${PORT}/ws/watch"
if [ -n "${GENERATED_TOKEN}" ]; then
  echo "  Access Token    : ${GENERATED_TOKEN}  (saved in ${ENV_FILE})"
fi
echo "  Logs            : journalctl -u ${SERVICE_NAME} -f"
echo "====================================================="
