FROM python:3.12-slim-bookworm

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m pip install --no-cache-dir --disable-pip-version-check 'psycopg[binary]==3.2.9' \
    && install -d -m 0700 -o 10001 -g 10001 /data

WORKDIR /opt/ai-overtime
COPY overtime/*.py ./overtime/
COPY fixtures/*.py ./fixtures/
COPY web/ ./web/
USER 10001:10001
EXPOSE 8765
CMD ["python3", "-B", "-m", "overtime.server", "--host", "0.0.0.0", "--port", "8765", "--data", "/data"]
