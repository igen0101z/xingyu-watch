FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOICE_CPU_HOST=0.0.0.0 \
    VOICE_CPU_PORT=18766 \
    VOICE_CPU_MODELS_DIR=/app/models \
    VOICE_CPU_KOKORO_VARIANT=fp16 \
    VOICE_CPU_COMPONENTS=asr,zh,ja \
    VOICE_CPU_AUTO_INSTALL=1

RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY NOTICE ./NOTICE
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x /app/entrypoint.sh

VOLUME ["/app/models"]
EXPOSE 18766

ENTRYPOINT ["/app/entrypoint.sh"]
