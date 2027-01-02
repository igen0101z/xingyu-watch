#!/usr/bin/env bash
# Installs the XingYu CPU voice service (Kokoro + SenseVoice) on Debian, Ubuntu or a Proxmox VE LXC.
# Everything stays in this folder. It never touches gateway/.venv or gateway/data/.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="watchbot-voice-cpu"
ENV_FILE="${SCRIPT_DIR}/.env"
# A setting of .env as the service reads it: the last one counts, without quotes and without a note behind it
from_env() {
  if [ ! -f "${ENV_FILE}" ]; then return; fi
  sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "${ENV_FILE}" | tail -n 1 |
    sed -E -e "s/^\"([^\"]*)\".*$/\1/; t" -e "s/^'([^']*)'.*$/\1/; t" -e "s/(^|[[:space:]])#.*$//; s/[[:space:]]+$//"
}
# What was chosen the last time stays. With the usual port again, the Gateway would no longer reach the service.
PORT="${VOICE_CPU_PORT:-$(from_env VOICE_CPU_PORT)}"
PORT="${PORT:-18766}"
HOST="${VOICE_CPU_HOST:-$(from_env VOICE_CPU_HOST)}"
HOST="${HOST:-127.0.0.1}"
VARIANT="${VOICE_CPU_KOKORO_VARIANT:-$(from_env VOICE_CPU_KOKORO_VARIANT)}"
# The same as usual_variant() in app/catalog.py: on ARM the half-sized models give no sound for many sentences
case "$(uname -m)" in aarch64|arm64) USUAL=fp32 ;; *) USUAL=fp16 ;; esac
VARIANT="${VARIANT:-${USUAL}}"
MODELS_DIR="${VOICE_CPU_MODELS_DIR:-}"
if [ -z "${MODELS_DIR}" ]; then
  MODELS_DIR="$(from_env VOICE_CPU_MODELS_DIR)"
  # After this folder was moved, .env still has the old place, and the models are here
  if [ -z "${MODELS_DIR}" ] || { [ ! -d "${MODELS_DIR}" ] && [ -d "${SCRIPT_DIR}/models" ]; }; then MODELS_DIR="${SCRIPT_DIR}/models"; fi
fi
# The newest that misaki supports, which turns text into sounds
PYTHON="3.12.16"
OLDEST="3.11"
COMPONENTS=""
ASSUME_YES=0
SETUP_SYSTEMD=1

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]

Options:
  --components <list>   Components to install, separated by commas: asr, zh, ja, or all
  --variant <fp16|fp32> Precision of the Kokoro models (default: fp16, about half the size; fp32 on ARM)
  --host <ip>           Address to listen on (default: 127.0.0.1; use 0.0.0.0 if the Gateway is on another host)
  --port <port>         Port to listen on (default: 18766)
  --no-systemd          Set up the environment and models only, without a systemd service
  --yes, -y             Skip the confirmation
  --help, -h            Show this help

When you install again, the precision, address and port stay as they were unless you give them here.
USAGE
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --components) COMPONENTS="${2:-}"; shift 2 ;;
    --variant) VARIANT="${2:-${USUAL}}"; shift 2 ;;
    --host) HOST="${2:-127.0.0.1}"; shift 2 ;;
    --port) PORT="${2:-18766}"; shift 2 ;;
    --no-systemd) SETUP_SYSTEMD=0; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

is_root() { [ "$(id -u)" -eq 0 ]; }

echo "====================================================="
echo "  XingYu speech service for the CPU (voice-cpu)"
echo "====================================================="
echo ""
echo "Components (Kokoro precision: ${VARIANT}):"
echo "  [asr] SenseVoice int8      Recognition (zh, ja, en, ko, yue)        163 MB  FunASR Model License (not open source)"
if [ "${VARIANT}" = "fp32" ]; then
  echo "  [zh]  Kokoro v1.1-zh       Chinese speech (100 voices)              379 MB  Apache-2.0"
  echo "  [ja]  Kokoro v1.0          Japanese speech (5 voices) and English   354 MB  Apache-2.0"
else
  echo "  [zh]  Kokoro v1.1-zh fp16  Chinese speech (100 voices)              217 MB  Apache-2.0"
  echo "  [ja]  Kokoro v1.0 fp16     Japanese speech (5 voices) and English   192 MB  Apache-2.0"
fi
echo ""

if [ -z "${COMPONENTS}" ]; then
  if [ "${ASSUME_YES}" -eq 1 ]; then
    COMPONENTS="asr,zh,ja"
  else
    echo "What do you want to install?"
    echo "  1) Everything (recognition, Chinese and Japanese)"
    echo "  2) Recognition and Chinese"
    echo "  3) Recognition and Japanese"
    echo "  4) Chinese and Japanese only, without recognition"
    echo "  5) Enter a list"
    echo "  0) Cancel"
    printf "Enter a number [1]: "
    read -r choice
    choice="${choice:-1}"
    case "${choice}" in
      1) COMPONENTS="asr,zh,ja" ;;
      2) COMPONENTS="asr,zh" ;;
      3) COMPONENTS="asr,ja" ;;
      4) COMPONENTS="zh,ja" ;;
      5)
        printf "Components, separated by commas (asr, zh, ja): "
        read -r COMPONENTS
        ;;
      0)
        echo "Canceled. Nothing was downloaded."
        exit 0
        ;;
      *)
        echo "Not an option: ${choice}" >&2
        exit 1
        ;;
    esac
  fi
fi

if [ -z "${COMPONENTS}" ]; then
  echo "No components selected. Nothing was downloaded."
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  if ! is_root || ! command -v apt-get >/dev/null 2>&1; then
    echo "python3 was not found. Install it first." >&2
    exit 1
  fi
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3
fi

# Show exactly what will be downloaded, and ask, BEFORE anything is installed
cd "${SCRIPT_DIR}"
python3 -m app.catalog plan --components "${COMPONENTS}" --variant "${VARIANT}"
if ! compgen -G ".python/cpython-${PYTHON}-*" >/dev/null; then echo "  Python ${PYTHON}: about 50 MB, into this folder only"; fi
echo "  Python packages: about 160 MB to download, 600 MB once installed"

if [ "${ASSUME_YES}" -ne 1 ]; then
  printf "\nInstall to %s? [y/N] " "${SCRIPT_DIR}"
  read -r confirm
  case "${confirm}" in
    y|Y|yes|YES) ;;
    *)
      echo "Canceled. Nothing was downloaded."
      exit 0
      ;;
  esac
fi

if command -v apt-get >/dev/null 2>&1 && is_root; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3-venv python3-pip
fi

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

echo "[voice-cpu] Downloading the models and checking their SHA-256..."
.venv/bin/python -m app.catalog install \
  --models-dir "${MODELS_DIR}" \
  --components "${COMPONENTS}" \
  --variant "${VARIANT}" \
  --yes >/dev/null

# Installing again with other options changes these lines and keeps everything else in the file
set_env() {
  touch "${ENV_FILE}"
  if [ -n "$(tail -c 1 "${ENV_FILE}")" ]; then echo >> "${ENV_FILE}"; fi  # the last line may have no end
  if grep -q "^$1=" "${ENV_FILE}"; then
    sed -i "s|^$1=.*|$1=$(printf %s "$2" | sed 's/[\\&|]/\\&/g')|" "${ENV_FILE}"  # a path can have an & in it
  else
    echo "$1=$2" >> "${ENV_FILE}"
  fi
}
set_env VOICE_CPU_HOST "${HOST}"
set_env VOICE_CPU_PORT "${PORT}"
set_env VOICE_CPU_KOKORO_VARIANT "${VARIANT}"
set_env VOICE_CPU_MODELS_DIR "\"${MODELS_DIR}\""  # there can be a space in it

if [ "${SETUP_SYSTEMD}" -eq 1 ] && command -v systemctl >/dev/null 2>&1 && is_root; then
  cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<UNIT
[Unit]
Description=XingYu CPU voice service (Kokoro + SenseVoice)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${SCRIPT_DIR}
EnvironmentFile=${ENV_FILE}
Environment=PYTHONUNBUFFERED=1
ExecStart=${SCRIPT_DIR}/.venv/bin/uvicorn app.main:app --host \${VOICE_CPU_HOST} --port \${VOICE_CPU_PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --quiet "${SERVICE_NAME}"
  systemctl restart "${SERVICE_NAME}"
  echo "[voice-cpu] The systemd service ${SERVICE_NAME} is running."
else
  echo "[voice-cpu] No systemd service was set up. To start it yourself:"
  echo "  cd ${SCRIPT_DIR} && set -a && . ./.env && set +a && .venv/bin/uvicorn app.main:app --host ${HOST} --port ${PORT}"
fi

ADDRESS="${HOST}"
if [ "${HOST}" = "0.0.0.0" ]; then
  ADDRESS="$(hostname -I 2>/dev/null | awk '{print $1}')"
  ADDRESS="${ADDRESS:-<IP address of this host>}"
fi
echo ""
echo "====================================================="
echo "  voice-cpu is installed"
echo "  Health check: http://${ADDRESS}:${PORT}/health"
echo "  Voices: http://${ADDRESS}:${PORT}/v1/voices"
if [ "${HOST}:${PORT}" = "127.0.0.1:18766" ]; then
  echo "  In the console, go to Settings → Speech and choose \"The Gateway’s host (CPU)\". It finds the service by itself"
else
  echo "  In the console, choose \"OpenAI-compatible speech service\" in Settings → Speech and enter this as both server URLs: http://${ADDRESS}:${PORT}/v1"
fi
echo "  Default voices: zf_001 for Chinese, jf_alpha for Japanese, af_heart for English"
if [ "${HOST}" != "127.0.0.1" ] && ! grep -q "^VOICE_CPU_API_KEY=." "${ENV_FILE}"; then
  echo "  Note: any device on your network can use this service. To limit it, add VOICE_CPU_API_KEY= to .env and enter the same key in the console."
fi
echo "  To remove it: ${SCRIPT_DIR}/uninstall.sh"
echo "====================================================="
