# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm

ARG UPSTREAM_REF=main
ENV UV_DEFAULT_INDEX=https://pypi.org/simple \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    MEDIACRAWLER_ROOT=/opt/MediaCrawler \
    DATA_ROOT=/data \
    PORT=8080

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git build-essential pkg-config gosu nodejs \
    libglib2.0-0 libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 \
    libatspi2.0-0 libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 \
    libxrandr2 libgbm1 libxcb1 libxkbcommon0 libasound2 libpango-1.0-0 \
    libcairo2 libudev1 fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

RUN git init "${MEDIACRAWLER_ROOT}" \
    && git -C "${MEDIACRAWLER_ROOT}" remote add origin https://github.com/NanmiCoder/MediaCrawler.git \
    && git -C "${MEDIACRAWLER_ROOT}" fetch --depth 1 origin "${UPSTREAM_REF}" \
    && git -C "${MEDIACRAWLER_ROOT}" checkout --detach FETCH_HEAD

WORKDIR ${MEDIACRAWLER_ROOT}
RUN uv sync --no-dev --default-index https://pypi.org/simple && uv run --no-sync playwright install --with-deps chromium

COPY scripts/patch_upstream_config.py /tmp/patch_upstream_config.py
RUN python /tmp/patch_upstream_config.py "${MEDIACRAWLER_ROOT}/config/base_config.py" && rm /tmp/patch_upstream_config.py

WORKDIR /app
COPY requirements-api.txt /app/requirements-api.txt
RUN pip install --no-cache-dir -r requirements-api.txt
COPY api.py /app/api.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && useradd --create-home --uid 10001 crawler \
    && mkdir -p /data/output /data/browser /data/logs \
    && chown -R crawler:crawler /app /opt/MediaCrawler /ms-playwright /data

EXPOSE 8080
ENTRYPOINT ["/app/entrypoint.sh"]
