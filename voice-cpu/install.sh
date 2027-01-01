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
VARIANT="${VARIANT:-fp16}"
MODELS_DIR="${VOICE_CPU_MODELS_DIR:-}"
if [ -z "${MODELS_DIR}" ]; then
  MODELS_DIR="$(from_env VOICE_CPU_MODELS_DIR)"
  # After this folder was moved, .env still has the old place, and the models are here
  if [ -z "${MODELS_DIR}" ] || { [ ! -d "${MODELS_DIR}" ] && [ -d "${SCRIPT_DIR}/models" ]; }; then MODELS_DIR="${SCRIPT_DIR}/models"; fi
fi
COMPONENTS=""
ASSUME_YES=0
SETUP_SYSTEMD=1

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]

Options:
  --components <list>   Components to install, separated by commas: asr, zh, ja, or all
  --variant <fp16|fp32> Precision of the Kokoro models (default: fp16, about half the size)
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
    --variant) VARIANT="${2:-fp16}"; shift 2 ;;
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

# misaki, which turns text into sounds, supports Python 3.10 to 3.12. Newer systems (Debian 13 has 3.13)
# get a Python of their own inside this folder; the system's Python stays as it is.
if [ ! -x .venv/bin/python ]; then
  echo "[voice-cpu] Creating the virtual environment ${SCRIPT_DIR}/.venv ..."
  if python3 -c 'import sys; sys.exit(not (3, 10) <= sys.version_info[:2] <= (3, 12))'; then
    python3 -m venv .venv
  else
    echo "[voice-cpu] The speech packages do not support this system's $(python3 --version). Downloading Python 3.12 into this folder (about 30 MB)..."
    python3 -m venv .uv
    .uv/bin/pip install --quiet --upgrade pip uv
    UV_PYTHON_INSTALL_DIR="${SCRIPT_DIR}/.python" .uv/bin/uv venv --quiet --seed --python 3.12 .venv
    rm -rf .uv
  fi
fi

echo "[voice-cpu] Installing the Python packages (CPU only, without PyTorch)..."
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt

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
