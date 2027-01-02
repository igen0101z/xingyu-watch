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
# Always the version that was tested. Older than 3.11, nobody would get an answer.
PYTHON="3.14.11"
OLDEST="3.11"
# These lines are the same in gateway/deploy/install-lxc.sh and voice-cpu/install.sh. They leave here a .venv with exactly this
# version of Python and the packages of requirements.txt. That Python is downloaded into this folder whatever the system has,
# and the one of the system stays as it is.
# The version of .venv, or nothing when there is none that works. One that was interrupted while it was made has no pip.
venv_version() {
  if .venv/bin/python -m pip --version >/dev/null 2>&1; then .venv/bin/python -c 'import platform; print(platform.python_version())'; fi
}
# While .venv is replaced, the one from before is .venv-before. The new one is complete once xingyu-ready is in it.
unfinished() { [ -e .venv-before ] && [ ! -e .venv/xingyu-ready ]; }
restore_venv() { if unfinished; then rm -rf .venv && mv .venv-before .venv; fi; }
new_venv() {
  if [ -e .venv ] && [ ! -w .venv ]; then
    echo "[XingYu] ${PWD}/.venv belongs to another user. To update it, run this again as that user, or with sudo." >&2
    return 1
  fi
  echo "[XingYu] Downloading Python ${PYTHON} into this folder (about 50 MB)..."
  rm -rf .uv && python3 -m venv .uv && .uv/bin/pip install --quiet --disable-pip-version-check "uv==0.14.0" &&
    .uv/bin/uv python install --quiet --no-bin "${PYTHON}" || return 1
  # Nothing has changed until here. From now on the one from before comes back when this is interrupted, such as by a lost
  # connection. The service would miss its files while they are replaced, so it is stopped, and started again in the end.
  # A lost connection sends its signal twice. The second one may not stop what the first one has started.
  trap 'trap "" HUP INT TERM; restore_venv || true; if [ -n "${STOPPED}" ]; then systemctl start "${SERVICE_NAME}"; fi' EXIT
  if [ "$(id -u)" -eq 0 ] && systemctl is-active --quiet "${SERVICE_NAME}" 2>/dev/null; then
    STOPPED="yes"
    systemctl stop "${SERVICE_NAME}" || return 1
  fi
  rm -rf .venv-before && if [ -e .venv ]; then mv .venv .venv-before; fi || return 1
  if ! .uv/bin/uv venv --quiet --seed --managed-python --python "${PYTHON}" .venv; then
    rm -rf .python/cpython-"${PYTHON}"-*  # uv does not repair a damaged one
    return 1
  fi
}
# The one from before is used when it is new enough. Otherwise this is the end.
use_venv_from_before() {
  echo "[XingYu] Python ${PYTHON} could not be installed. See the messages above." >&2
  restore_venv
  local now
  now="$(venv_version)"
  if [ -z "${now}" ] || [ "$(printf '%s\n' "${OLDEST}" "${now}" | sort -V | head -n 1)" != "${OLDEST}" ]; then
    echo "[XingYu] Check the network, then run this again." >&2
    exit 1
  fi
  echo "[XingYu] Python ${now} is used for now. The next time, it is tried again."
}
install_packages() { .venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt; }

export UV_PYTHON_INSTALL_DIR="${PWD}/.python"
STOPPED=""
restore_venv  # the last time was interrupted
if [ "$(venv_version)" != "${PYTHON}" ] && ! new_venv; then use_venv_from_before; fi
echo "[XingYu] Installing the Python packages..."
if ! install_packages; then
  if ! unfinished; then exit 1; fi
  use_venv_from_before
  install_packages
fi
if [ "$(venv_version)" = "${PYTHON}" ]; then touch .venv/xingyu-ready; fi
rm -rf .venv-before .uv || true
# The end of these lines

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
