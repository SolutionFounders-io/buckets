FROM python:3.15-alpine

LABEL org.opencontainers.image.source=https://github.com/SolutionFounders-io/buckets \
      org.opencontainers.image.description="Self-hosted static-site buckets with a file-manager dashboard"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data/buckets

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /data/buckets \
    && chown -R 1000:1000 /data

COPY app.py deploys.py ./
COPY templates ./templates
COPY static ./static

# uid 1000, so files in /srv/raylab/buckets on the host belong to the normal user.
USER 1000:1000
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8080/health || exit 1
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", "--access-logfile", "-", "app:app"]
