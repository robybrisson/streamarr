# Streamarr: API + picker (8902) and range server (8901) in one image.
# Standard library only, so the image is just Python and the source.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="Streamarr" \
      org.opencontainers.image.description="Play torrent-backed streams in Jellyfin while Sonarr/Radarr fetch the library copy" \
      org.opencontainers.image.source="https://github.com/robybrisson/streamarr" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STREAMARR_IN_CONTAINER=1 \
    STREAMARR_CONFIG=/config/config.json \
    STREAMARR_DB_PATH=/config/streamarr.db \
    STREAMARR_QOS_STATE_PATH=/config/qos-state.json \
    PUID=1000 \
    PGID=1000 \
    UMASK=002

WORKDIR /app
COPY streamarr/ /app/streamarr/
COPY config.example.json LICENSE README.md /app/

VOLUME ["/config"]
EXPOSE 8902 8901

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8902/api/health', timeout=4); sys.exit(0)" || exit 1

CMD ["python", "-m", "streamarr.run"]
