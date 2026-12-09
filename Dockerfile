FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    SQLITE_PATH=/data/envmon.db

WORKDIR /app

ARG GAIA_REQUIREMENTS=requirements.txt
COPY requirements*.txt ./
COPY --chown=10001:10001 config ./config
COPY --chown=10001:10001 src ./src
COPY --chown=10001:10001 gaia_field_app.html ./

RUN python -m pip install --no-cache-dir --no-compile -r "${GAIA_REQUIREMENTS}" \
    && groupadd --gid 10001 gaia \
    && useradd --uid 10001 --gid 10001 --no-create-home gaia \
    && install -d -o gaia -g gaia /data

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/health', timeout=4).close()"]

CMD ["sh", "-c", "exec uvicorn src.api:app --host 0.0.0.0 --port \"$PORT\""]
