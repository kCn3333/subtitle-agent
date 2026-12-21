FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix wamerican \
    && ffmpeg -version >/dev/null && mkvextract --version >/dev/null \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 subtitle-agent && useradd --system --uid 10001 --gid subtitle-agent --home-dir /app subtitle-agent
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM base AS test-deps
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt

FROM test-deps AS audit
RUN pip-audit -r requirements.txt

FROM test-deps AS test
COPY pytest.ini ruff.toml compose.example.yml ./
COPY app app
COPY tests tests
COPY ocr_worker ocr_worker
ARG PYTEST_WORKERS=2
RUN ruff check app ocr_worker tests && pytest -q -n "$PYTEST_WORKERS"

FROM base AS runtime
ARG VCS_REF="unknown"
ARG VERSION="dev"
RUN mkdir -p /data && chown subtitle-agent:subtitle-agent /data
COPY app app
LABEL org.opencontainers.image.source="https://github.com/kCn3333/subtitle-agent" \
      org.opencontainers.image.description="Lightweight Subtitle Agent foundation" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.revision="$VCS_REF" \
      org.opencontainers.image.version="$VERSION"
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["python", "-c", "import json,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)); assert d['status']=='ok'"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
