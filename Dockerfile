FROM python:3.12-slim AS api

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    ULYTAU_ENV=production \
    ULYTAU_CONFIG=/app/config/settings.json \
    ULYTAU_DB=/app/data/ulytau.db \
    ULYTAU_FRAMES=/app/data/frames \
    ULYTAU_RUNTIME=/app/data/runtime \
    ULYTAU_MODELS=/app/models

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates fonts-dejavu-core && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --user-group ulytau
WORKDIR /app
# Include the referenced requirements-core.txt, not only the outer manifest.
COPY requirements*.txt ./
RUN python -m pip install -r requirements-core.txt
COPY --chown=10001:10001 backend ./backend
COPY --chown=10001:10001 frontend ./frontend
COPY --chown=10001:10001 scripts ./scripts
COPY --chown=10001:10001 LICENSE README.md ./
RUN mkdir -p /app/config /app/data/frames /app/data/runtime /app/models \
    && chown -R 10001:10001 /app/config /app/data /app/models
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=3).read()"
CMD ["python", "-m", "uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM api AS cv
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 ffmpeg && rm -rf /var/lib/apt/lists/*
RUN python -m pip install -r requirements-cpu-lock.txt
ENV YOLO_CONFIG_DIR=/app/data/ultralytics \
    TORCH_HOME=/app/models/torch \
    HF_HOME=/app/models/huggingface \
    XDG_CACHE_HOME=/app/models/cache \
    OPENCV_LOG_LEVEL=SILENT \
    OPENCV_FFMPEG_LOGLEVEL=-8
USER 10001:10001
HEALTHCHECK NONE
CMD ["python", "-m", "backend.worker", "--help"]
