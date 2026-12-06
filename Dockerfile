# syntax=docker/dockerfile:1
FROM python:3.14-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libc6-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && python -c "import crcmod._crcfunext, pydantic, pydantic_settings, immich_backup; print('Python 3.14 venv + crcmod C extension verified')"

FROM python:3.14-slim AS runtime

LABEL org.opencontainers.image.source="https://github.com/zzbazzzbaz/immich-data-backups-server" \
      org.opencontainers.image.description="Automated Immich media & PostgreSQL cold backup daemon for Aliyun OSS" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
VOLUME ["/state"]

HEALTHCHECK --interval=1m --timeout=10s --start-period=15s --retries=3 \
    CMD ["python", "-m", "immich_backup", "healthcheck"]

ENTRYPOINT ["python", "-m", "immich_backup"]
CMD ["daemon"]
