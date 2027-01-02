#!/usr/bin/env sh
set -eu

MODELS_DIR="${VOICE_CPU_MODELS_DIR:-/app/models}"
COMPONENTS="${VOICE_CPU_COMPONENTS:-}"
VARIANT="${VOICE_CPU_KOKORO_VARIANT:-}"  # empty: what is usual for this processor
AUTO_INSTALL="${VOICE_CPU_AUTO_INSTALL:-1}"

if [ "${AUTO_INSTALL}" = "1" ] && [ -n "${COMPONENTS}" ]; then
  python -m app.catalog install \
    --models-dir "${MODELS_DIR}" \
    --components "${COMPONENTS}" \
    ${VARIANT:+--variant "${VARIANT}"} \
    --yes
fi

exec uvicorn app.main:app \
  --host "${VOICE_CPU_HOST:-0.0.0.0}" \
  --port "${VOICE_CPU_PORT:-18766}"
