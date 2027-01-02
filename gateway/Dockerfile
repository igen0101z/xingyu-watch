FROM python:3.14.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WATCHBOT_HOST=0.0.0.0 \
    WATCHBOT_PORT=18765 \
    WATCHBOT_FORWARDED_ALLOW_IPS=127.0.0.1 \
    WATCHBOT_MAKE_FIRST_KEY=1 \
    WATCHBOT_IN_CONTAINER=1

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static

VOLUME ["/app/data"]
EXPOSE 18765

CMD ["sh", "-c", "exec uvicorn app.main:app --host \"${WATCHBOT_HOST:-0.0.0.0}\" --port \"${WATCHBOT_PORT:-18765}\" --proxy-headers --forwarded-allow-ips \"${WATCHBOT_FORWARDED_ALLOW_IPS:-127.0.0.1}\""]
