#!/usr/bin/env bash
# Removes the XingYu CPU voice service: systemd unit, models and Python environment. If the Gateway on this machine
# was using it, the Gateway goes back to "no voice" (text only).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="watchbot-voice-cpu"
GATEWAY_SERVICE="watchbot"
GATEWAY_CONFIG="${SCRIPT_DIR}/../gateway/data/runtime_config.json"
ENV_FILE="${SCRIPT_DIR}/.env"
ASSUME_YES=0
RESET_GATEWAY="auto"  # auto | yes | no

usage() {
  cat <<'USAGE'
Usage: ./uninstall.sh [options]

Options:
  --reset-gateway-config   Always set the Gateway back to text only
  --keep-gateway-config    Leave the Gateway's settings as they are
  --yes, -y                Skip the confirmation
  --help, -h               Show this help
USAGE
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --reset-gateway-config) RESET_GATEWAY="yes"; shift ;;
    --keep-gateway-config) RESET_GATEWAY="no"; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

# A setting of .env as the service reads it: the last one counts, without quotes and without a note behind it
from_env() {
  if [ ! -f "${ENV_FILE}" ]; then return; fi
  sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "${ENV_FILE}" | tail -n 1 |
    sed -E -e "s/^\"([^\"]*)\".*$/\1/; t" -e "s/^'([^']*)'.*$/\1/; t" -e "s/(^|[[:space:]])#.*$//; s/[[:space:]]+$//"
}
PORT="$(from_env VOICE_CPU_PORT)"
PORT="${PORT:-18766}"
MODELS_DIR="$(from_env VOICE_CPU_MODELS_DIR)"
MODELS_DIR="${MODELS_DIR:-${SCRIPT_DIR}/models}"
has_systemd() { command -v systemctl >/dev/null 2>&1 && [ "$(id -u)" -eq 0 ]; }

echo "This will be removed:"
echo "  - The systemd service, if there is one: ${SERVICE_NAME}"
echo "  - The speech models: ${MODELS_DIR}"
echo "  - The Python environment and the settings: .venv, .python and .env in ${SCRIPT_DIR}"

if [ "${ASSUME_YES}" -ne 1 ]; then
  printf "\nRemove voice-cpu completely? [y/N] "
  read -r confirm
  case "${confirm}" in
    y|Y|yes|YES) ;;
    *)
      echo "Canceled. Nothing was removed."
      exit 0
      ;;
  esac
fi

if has_systemd && [ -f "/etc/systemd/system/${SERVICE_NAME}.service" ]; then
  systemctl disable --now --quiet "${SERVICE_NAME}" || true
  rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
  systemctl daemon-reload
fi

# Removes only the folders this service created, also when the models are somewhere else
(cd "${SCRIPT_DIR}" && python3 -m app.catalog uninstall --models-dir "${MODELS_DIR}" >/dev/null)
rm -rf "${SCRIPT_DIR}/.venv" "${SCRIPT_DIR}/.venv-before" "${SCRIPT_DIR}/.python" "${SCRIPT_DIR}/.uv" "${ENV_FILE}"

gateway_data="$(dirname "${GATEWAY_CONFIG}")"
if [ "${RESET_GATEWAY}" != "no" ] && [ -d "${gateway_data}" ] && [ ! -x "${gateway_data}" ]; then
  echo "[voice-cpu] The Gateway's settings belong to another user and were not changed. If the Gateway used this service, change that in the console."
elif [ "${RESET_GATEWAY}" != "no" ] && [ -f "${GATEWAY_CONFIG}" ]; then
  result="$(cd "${SCRIPT_DIR}" && python3 -m app.gateway_config "${GATEWAY_CONFIG}" "${PORT}" "${RESET_GATEWAY}")"
  case "${result}" in
    reset | backup)
      if [ "${result}" = "backup" ]; then
        echo "[voice-cpu] It was the Gateway's backup speech service and was removed there."
      else
        echo "[voice-cpu] The Gateway is set back to text only."
      fi
      # A running Gateway keeps its settings in memory and would write the old ones back
      if has_systemd && systemctl is-active --quiet "${GATEWAY_SERVICE}"; then
        systemctl restart "${GATEWAY_SERVICE}"
        echo "[voice-cpu] The Gateway was restarted."
      else
        echo "[voice-cpu] If the Gateway is running, restart it to apply this."
      fi
      ;;
    other) echo "[voice-cpu] The Gateway was not using this service. Its settings were not changed." ;;
    *) echo "[voice-cpu] The Gateway's settings could not be changed (${result}). Change them in the console." ;;
  esac
fi

echo "[voice-cpu] Removed."
