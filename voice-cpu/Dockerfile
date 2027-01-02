FROM python:3.12.16-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOICE_CPU_HOST=0.0.0.0 \
    VOICE_CPU_PORT=18766 \
    VOICE_CPU_MODELS_DIR=/app/models \
    VOICE_CPU_COMPONENTS=asr,zh,ja \
    VOICE_CPU_AUTO_INSTALL=1

RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# mojimoji has no ready file for ARM (a Mac with an Apple chip, many a NAS), so it is built there. The compiler goes again.
RUN set -eu; \
    arm=""; if [ "$(uname -m)" != x86_64 ]; then arm=1; apt-get update -qq; apt-get install -y -qq --no-install-recommends g++; fi; \
    pip install --no-cache-dir --upgrade pip; \
    pip install --no-cache-dir -r requirements.txt; \
    if [ -n "${arm}" ]; then apt-get purge -y -qq --auto-remove g++; rm -rf /var/lib/apt/lists/*; fi

COPY app ./app
COPY NOTICE ./NOTICE
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x /app/entrypoint.sh

VOLUME ["/app/models"]
EXPOSE 18766

ENTRYPOINT ["/app/entrypoint.sh"]
