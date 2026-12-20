# syntax=docker/dockerfile:1
# Local AkôHub - standard library only, nothing to pip install.
#   docker build -t akohub-local:dev .
#   docker run -d --name akohub -p 127.0.0.1:8787:8787 -v akohub-data:/data akohub-local:dev
FROM python:3.12-slim

LABEL org.opencontainers.image.title="akohub-local" \
      org.opencontainers.image.description="Local AkôHub: SHA-256 index of pointers to workflow data (alpha)"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# unprivileged user; /data is owned by it so a new named volume inherits that ownership
RUN groupadd --system --gid 10001 akohub \
 && useradd --system --uid 10001 --gid akohub --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin akohub \
 && mkdir -p /data \
 && chown akohub:akohub /data

WORKDIR /app
# code stays root-owned and read-only for the akohub user; only /data is writable
COPY akohub_local/ /app/akohub_local/

USER akohub
EXPOSE 8787
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=4).status == 200 else 1)"]

# arguments given to `docker run ... akohub-local:dev <args>` replace CMD (keep --host 0.0.0.0 --data /data)
ENTRYPOINT ["python", "-m", "akohub_local"]
CMD ["--host", "0.0.0.0", "--port", "8787", "--data", "/data"]
