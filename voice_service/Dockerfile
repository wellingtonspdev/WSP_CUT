# Isolated Pipecat 1.16.0 Voice Microservice for VICE CUT AI / PeakCut
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PEAKCUT_DATA=/data \
    PEAKCUT_MODELS=/data/models \
    VOICE_SERVICE_HOST=0.0.0.0 \
    VOICE_SERVICE_PORT=8770

RUN apt-get update && apt-get install -y --no-install-recommends \
      espeak-ng libsndfile1 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY voice_service/requirements.txt /app/voice_service/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/voice_service/requirements.txt

COPY voice_service /app/voice_service

RUN useradd -m -u 1000 voice && mkdir -p /data/models && chown -R voice:voice /app /data
USER voice

EXPOSE 8770

HEALTHCHECK --interval=20s --timeout=4s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8770/healthz || exit 1

CMD ["python", "-m", "voice_service.app"]
