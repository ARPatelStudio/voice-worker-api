# syntax=docker/dockerfile:1

FROM python:3.11-slim

# Set to "false" via --build-arg if you only want English + Hindi for a smaller Docker image
ARG INSTALL_REGIONAL_VOICES=true

LABEL org.opencontainers.image.title="Universal Pan-India (EN + HI + MR + TE + ML) Piper TTS & Multi-BGM Worker (512MB RAM Optimized)" \
      org.opencontainers.image.description="Platform-agnostic FastAPI + Piper TTS (English, Hindi, Marathi, Telugu, Malayalam + Custom Models) + Streaming FFmpeg Multi-BGM microservice"

# Low-RAM, UTF-8 (All Indian Unicode Scripts Safe) & Runtime Defaults (overridable via platform env vars)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    MALLOC_ARENA_MAX=2 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    PORT=10000 \
    MODELS_DIR=/app/models \
    BGM_DIR=/app/bgm \
    DEFAULT_BGM_TRACK=suspense \
    BGM_PATH=/app/bgm/suspense.ogg \
    VOICE_WORK_ROOT=/tmp/voice_worker_jobs \
    MAX_CONCURRENT_JOBS=1 \
    JOB_TTL_SECONDS=1800 \
    # Keep false on Render Free Tier so worker sleeps when idle (n8n wakes it up before use)
    ENABLE_SELF_PING=false \
    SELF_PING_INTERVAL=600

# System dependencies: wget (downloads/healthcheck), ffmpeg (streaming mix), tini (PID 1 reaper)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      ca-certificates \
      wget \
      ffmpeg \
      tini && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Prepare plug-and-play directories for voices and BGM tracks
RUN mkdir -p /app/models /app/bgm

# 1. Download 4 English Piper Voices (Medium ONNX models)
RUN wget -q --tries=3 --timeout=45 -O /app/models/ryan.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/medium/en_US-ryan-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/ryan.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/medium/en_US-ryan-medium.onnx.json?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/amy.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/amy.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/amy/medium/en_US-amy-medium.onnx.json?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/lessac.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/lessac.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/alan.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/alan.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx.json?download=true"

# 2. Download 3 Hindi Piper Voices (Male: pratham, rohan | Female: priyamvada)
RUN wget -q --tries=3 --timeout=45 -O /app/models/pratham.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/pratham/medium/hi_IN-pratham-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/pratham.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/pratham/medium/hi_IN-pratham-medium.onnx.json?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/priyamvada.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/priyamvada.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx.json?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/rohan.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/rohan/medium/hi_IN-rohan-medium.onnx?download=true" && \
    wget -q --tries=3 --timeout=45 -O /app/models/rohan.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/rohan/medium/hi_IN-rohan-medium.onnx.json?download=true"

# 3. Download Verified Indian Regional Piper Voices (Marathi: mr_IN | Telugu: te_IN | Malayalam: ml_IN)
# Tip: You can also drop any custom *.onnx + *.onnx.json inside your repo's models/ folder — COPY . . below auto-merges them!
RUN if [ "$INSTALL_REGIONAL_VOICES" = "true" ]; then \
      wget -q --tries=3 --timeout=45 -O /app/models/marathi.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/mr/mr_IN/google/medium/mr_IN-google-medium.onnx?download=true" && \
      wget -q --tries=3 --timeout=45 -O /app/models/marathi.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/mr/mr_IN/google/medium/mr_IN-google-medium.onnx.json?download=true" && \
      wget -q --tries=3 --timeout=45 -O /app/models/maya.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/te/te_IN/maya/medium/te_IN-maya-medium.onnx?download=true" && \
      wget -q --tries=3 --timeout=45 -O /app/models/maya.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/te/te_IN/maya/medium/te_IN-maya-medium.onnx.json?download=true" && \
      wget -q --tries=3 --timeout=45 -O /app/models/meera.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/ml/ml_IN/meera/medium/ml_IN-meera-medium.onnx?download=true" && \
      wget -q --tries=3 --timeout=45 -O /app/models/meera.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/ml/ml_IN/meera/medium/ml_IN-meera-medium.onnx.json?download=true"; \
    fi

# 4. Default Royalty-Free Suspense Background Music (stored in /app/bgm/)
# Tip: Add custom bgm/*.mp3 or bgm/*.ogg in your Git repo — COPY . . below merges them automatically!
RUN wget -q --tries=3 --timeout=45 -O /app/bgm/suspense.ogg "https://raw.githubusercontent.com/wesnoth/wesnoth/master/data/core/music/suspense.ogg"

# Universal Boot Wrapper (dynamic PORT + optional self-ping + graceful tini shutdown)
COPY --chmod=755 <<'EOF' /usr/local/bin/universal-entrypoint.sh
#!/bin/sh
set -eu

TARGET_PORT="${PORT:-10000}"

# Optional Lightweight Self-Ping Loop (disabled by default to save Free Tier hours)
if [ "${ENABLE_SELF_PING:-false}" = "true" ]; then
  PUBLIC_URL="${PUBLIC_BASE_URL:-}"
  if [ -z "$PUBLIC_URL" ]; then
    if [ -n "${RENDER_EXTERNAL_URL:-}" ]; then
      PUBLIC_URL="${RENDER_EXTERNAL_URL%/}"
    elif [ -n "${RAILWAY_PUBLIC_DOMAIN:-}" ]; then
      PUBLIC_URL="https://${RAILWAY_PUBLIC_DOMAIN%/}"
    elif [ -n "${KOYEB_PUBLIC_DOMAIN:-}" ]; then
      PUBLIC_URL="https://${KOYEB_PUBLIC_DOMAIN%/}"
    elif [ -n "${FLY_APP_NAME:-}" ]; then
      PUBLIC_URL="https://${FLY_APP_NAME}.fly.dev"
    fi
  fi

  case "$PUBLIC_URL" in
    https://*)
      INTERVAL="${SELF_PING_INTERVAL:-600}"
      case "$INTERVAL" in
        ""|*[!0-9]*) INTERVAL=600 ;;
      esac
      if [ "$INTERVAL" -lt 60 ]; then INTERVAL=60; fi
      PING_URL="${PUBLIC_URL%/}/health"

      (
        set +e
        while true; do
          sleep "$INTERVAL"
          wget -qO /dev/null -T 10 "$PING_URL" 2>/dev/null || true
        done
      ) &
      ;;
  esac
fi

if [ "$$" -eq 1 ] && command -v tini >/dev/null 2>&1; then
  exec tini -- uvicorn main:app --host 0.0.0.0 --port "$TARGET_PORT" --workers 1 --timeout-keep-alive 30
else
  exec uvicorn main:app --host 0.0.0.0 --port "$TARGET_PORT" --workers 1 --timeout-keep-alive 30
fi
EOF

# Copy application code + any custom repo models/ or bgm/ files, then switch to non-root user
COPY . .
RUN useradd --create-home --uid 10001 appuser && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 10000

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD sh -c 'wget -qO- "http://127.0.0.1:${PORT:-10000}/health" >/dev/null || exit 1'

ENTRYPOINT ["/usr/local/bin/universal-entrypoint.sh"]
