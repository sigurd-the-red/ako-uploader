IMAGE ?= akoflow-uploader:local

.PHONY: test build build-full dry-run
test:
	python -m pytest -q

build:
	docker build -t $(IMAGE) .

build-full:
	docker build --build-arg WITH_OPTIONAL=1 -t $(IMAGE) .

# Example: make dry-run DEST=s3://bucket/prefix SRC=./examples/workspace
dry-run:
	python -m akoflow_upload --destination $(DEST) --source-dir $(SRC) --dry-run
