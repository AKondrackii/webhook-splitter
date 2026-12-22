FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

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

ENTRYPOINT ["python", "-m", "splitter"]
CMD ["--config", "/app/config/config.yaml"]
