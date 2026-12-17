FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

ARG WITH_OPTIONAL=0
WORKDIR /app
COPY requirements.txt requirements-optional.txt pyproject.toml ./
RUN pip install -r requirements.txt \
    && if [ "$WITH_OPTIONAL" = "1" ]; then pip install -r requirements-optional.txt; fi
COPY akoflow_upload ./akoflow_upload
RUN pip install --no-deps .

# No ENTRYPOINT on purpose: AkôFlow's local Docker runtime runs
# `docker run <image> <entrypoint> <arguments>`, so an image ENTRYPOINT would be prefixed
# to the activity's own command (the GCS and Dataverse uploaders learned this the hard way).
# The activity declares `entrypoint: akoflow-upload`.
CMD ["akoflow-upload", "--help"]
