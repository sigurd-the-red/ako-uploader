# syntax=docker/dockerfile:1
#   docker build -t akoflow-uploader:local .
#   docker build -t akoflow-uploader:local --build-arg WITH_OPTIONAL=1 .   # + pyarrow, zstandard
#
# Two deliberate deviations from the usual Dockerfile advice, both required by AkôFlow's
# local Docker runtime (internal/provider/local/adapter.go):
#  * The image runs as root. AkôFlow starts activity containers without --user and shares one
#    workspace volume between them; the science images before the uploader write it as root,
#    and the uploader must write metadata_uploads.json, .akoflow-uploads/ and its state dir there.
#  * No ENTRYPOINT, and a shell must exist. AkôFlow runs `docker run <image> <entrypoint> <args>`
#    and, to seed a workspace, `docker run <image> sh -c 'cp -an … && exec "$@"' …`. An image
#    ENTRYPOINT would be prefixed to that command, and a distroless/scratch image has no sh/cp.
# Do not "fix" either without changing AkôFlow first.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="akoflow-uploader" \
      org.opencontainers.image.description="AkôFlow upload activity: S3, GCS, Dataverse, local; AkôHub pointers" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

ARG WITH_OPTIONAL=0
WORKDIR /app

# Dependencies first (they change rarely): the requirement files are bind-mounted, never copied
# into a layer, and pip's download cache lives in a BuildKit cache mount, so rebuilding after a
# code change reuses this layer and a dependency change does not re-download everything.
RUN --mount=type=bind,source=requirements.txt,target=/tmp/req/requirements.txt \
    --mount=type=bind,source=requirements-optional.txt,target=/tmp/req/requirements-optional.txt \
    --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/req/requirements.txt \
    && if [ "$WITH_OPTIONAL" = "1" ]; then pip install -r /tmp/req/requirements-optional.txt; fi

COPY pyproject.toml ./
COPY akoflow_upload ./akoflow_upload
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps . \
    && akoflow-upload --help > /dev/null

CMD ["akoflow-upload", "--help"]
