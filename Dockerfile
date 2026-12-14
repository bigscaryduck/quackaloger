# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    QUACK_CONFIG_DIR=/config \
    QUACK_BROWSE_ROOTS=/data \
    QUACK_HOST=0.0.0.0 \
    QUACK_PORT=8080

RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu tini libarchive-tools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY quackaloger ./quackaloger
RUN pip install . && rm -rf /root/.cache

# Stamped by CI so the UI and /version show exactly which build is running.
ARG QUACK_COMMIT=""
ARG QUACK_BUILD_DATE=""
ENV QUACK_COMMIT=${QUACK_COMMIT} \
    QUACK_BUILD_DATE=${QUACK_BUILD_DATE}

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

VOLUME ["/config"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"QUACK_PORT\",\"8080\")}/healthz', timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["quackaloger"]
