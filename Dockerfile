FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY --chmod=0644 splitter/requirements.txt ./splitter/requirements.txt
RUN python -m pip install --no-cache-dir -r splitter/requirements.txt

COPY --chmod=0644 splitter/*.py ./splitter/
ARG BUILD_VERSION=dev
RUN python -c 'from pathlib import Path; import sys; Path("splitter/__init__.py").write_text("__version__ = " + repr(sys.argv[1]) + "\n", encoding="utf-8")' "$BUILD_VERSION" \
    && chmod 0755 /app/splitter \
    && groupadd --gid 10001 splitter \
    && useradd --uid 10001 --gid splitter --no-create-home splitter \
    && install -d -o splitter -g splitter /app/logs

USER splitter
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["curl", "-fsS", "--noproxy", "127.0.0.1", "-o", "/dev/null", "http://127.0.0.1:8080/health"]

ENTRYPOINT ["python", "-m", "splitter"]
CMD ["--config", "/app/config/config.yaml"]
