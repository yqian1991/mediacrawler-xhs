# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm

ARG UPSTREAM_REF=main
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    MEDIACRAWLER_ROOT=/opt/MediaCrawler \
    DATA_ROOT=/data \
    PORT=8080

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git build-essential pkg-config \
    libglib2.0-0 libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 \
    libatspi2.0-0 libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 \
    libxrandr2 libgbm1 libxcb1 libxkbcommon0 libasound2 libpango-1.0-0 \
    libcairo2 libudev1 fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

RUN git clone --depth 1 --branch "${UPSTREAM_REF}" https://github.com/NanmiCoder/MediaCrawler.git "${MEDIACRAWLER_ROOT}"

WORKDIR ${MEDIACRAWLER_ROOT}
RUN uv sync --no-dev && uv run playwright install --with-deps chromium

COPY scripts/patch_upstream_config.py /tmp/patch_upstream_config.py
RUN python /tmp/patch_upstream_config.py "${MEDIACRAWLER_ROOT}/config/base_config.py" && rm /tmp/patch_upstream_config.py

WORKDIR /app
COPY requirements-api.txt /app/requirements-api.txt
RUN pip install --no-cache-dir -r requirements-api.txt
COPY api.py /app/api.py

RUN mkdir -p /data/output /data/browser /data/logs \
    && useradd --create-home --uid 10001 crawler \
    && chown -R crawler:crawler /data /app /opt/MediaCrawler /ms-playwright

USER crawler
EXPOSE 8080
CMD ["sh", "-c", "uvicorn api:app --host 0.0.0.0 --port ${PORT:-8080}"]
