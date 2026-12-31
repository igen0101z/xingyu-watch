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

from_env() { if [ -f "${ENV_FILE}" ]; then sed -n "s/^$1=//p" "${ENV_FILE}" | tail -n 1; fi; }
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
rm -rf "${SCRIPT_DIR}/.venv" "${SCRIPT_DIR}/.python" "${SCRIPT_DIR}/.uv" "${ENV_FILE}"

gateway_data="$(dirname "${GATEWAY_CONFIG}")"
if [ "${RESET_GATEWAY}" != "no" ] && [ -d "${gateway_data}" ] && [ ! -x "${gateway_data}" ]; then
  echo "[voice-cpu] The Gateway's settings belong to another user and were not changed. If the Gateway used this service, change that in the console."
elif [ "${RESET_GATEWAY}" != "no" ] && [ -f "${GATEWAY_CONFIG}" ]; then
  result="$(python3 - "${GATEWAY_CONFIG}" "${PORT}" "${RESET_GATEWAY}" <<'PY'
import json
import os
import re
import shutil
import sys

path, port, mode = sys.argv[1:4]
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
except (OSError, ValueError) as exc:
    print(f"unreadable: {exc}")
    raise SystemExit
urls = f"{data.get('shared_voice_asr_base_url') or ''} {data.get('shared_voice_tts_base_url') or ''}"
uses_it = data.get("shared_voice_provider") == "openai_audio" and re.search(rf":{port}(?!\d)|voice-cpu", urls)
if mode != "yes" and not uses_it:
    print("other")
    raise SystemExit
data.update(shared_voice_provider="none", shared_voice_asr_base_url="", shared_voice_tts_base_url="")
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
shutil.copymode(path, tmp)
if hasattr(os, "chown"):
    os.chown(tmp, os.stat(path).st_uid, os.stat(path).st_gid)
os.replace(tmp, path)
print("reset")
PY
)"
  case "${result}" in
    reset)
      echo "[voice-cpu] The Gateway is set back to text only."
      # A running Gateway keeps its settings in memory and would write the old ones back
      if has_systemd && systemctl is-active --quiet "${GATEWAY_SERVICE}"; then
        systemctl restart "${GATEWAY_SERVICE}"
        echo "[voice-cpu] The Gateway was restarted."
      else
        echo "[voice-cpu] If the Gateway is running, restart it to apply this."
      fi
      ;;
    other) echo "[voice-cpu] The Gateway was not using this service. Its settings were not changed." ;;
    *) echo "[voice-cpu] The Gateway's settings could not be read (${result}). Change them in the console." ;;
  esac
fi

echo "[voice-cpu] Removed."
