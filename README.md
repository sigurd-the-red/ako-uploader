# AkôFlow uploader

An activity for [AkôFlow](https://akoflow.com) workflows. It stores a workflow's results in **S3**, **Google Cloud Storage**,
**Dataverse** or a **folder**, checks every stored file, and tells **AkôHub** where each file is.

AkôHub is too small for the data itself, so it keeps pointers: the SHA-256 of a file and its address. Before the uploader stores a
file, it asks AkôHub whether that SHA-256 is known. A known file is not uploaded again; the run just points to it. So 500 runs whose
results take only 3 different values store 3 files.

This branch has everything of `claude/run-dates-to-akohub`, which [keeps the date of a run in AkôHub](#keep-the-date-of-a-run-in-akôhub)
instead of in the stored file. On top of that, the earthquake workflow draws its four pictures without the date.

**[HOW-TO-UPLOAD.md](HOW-TO-UPLOAD.md) shows how to upload a workflow's results, in four simple steps.**

This is an alpha version for testing. [TESTING.md](TESTING.md) shows how to test everything below.

## What is in this repository

| Folder | What it is |
|---|---|
| [`akoflow-driver-uploader`](akoflow-driver-uploader/README.md) | the uploader, `akoflow-upload`: a command, and the Docker image that workflows use |
| [`akoflow-driver-uploader/workflow-editor`](akoflow-driver-uploader/workflow-editor/README.md) | a page that adds an upload to a workflow; open `index.html` in a browser |
| [`akohub-local`](akohub-local/README.md) | a small AkôHub for your own computer, with pages and an API |
| [`workflows`](workflows) | test workflows: S3, Google Cloud Storage, earthquakes with Dataverse, and a small one without an upload |
| [`akoflow-driver-uploader/dev`](akoflow-driver-uploader/dev/compose.yaml) | a test stack for Docker: AkôHub, Silo (S3) and a stand-in for Google Cloud Storage; and a script that collects logs for a report |

## Start

With Docker, in `akoflow-driver-uploader/dev`:

```bash
docker compose --profile build build uploader-image   # builds the image akoflow-uploader:local
docker compose up -d --build                          # AkôHub on http://localhost:8787, Silo on http://localhost:9001
```

Then add an upload to your workflow, with the [workflow editor](akoflow-driver-uploader/workflow-editor/README.md) or by hand:

```yaml
- name: publish
  cpuLimit: "1"
  memoryLimit: 512Mi          # always set it: without it AkôFlow gives 16 MiB
  dependsOn: [analyse]        # the uploader sees the files of these activities
  expectedOutputs: [akoflow-upload-manifest.json]
  command:
    entrypoint: akoflow-upload
    environment:
      AWS_ACCESS_KEY_ID: akoflowtest
      AWS_SECRET_ACCESS_KEY: akoflowtest123
      AWS_ENDPOINT_URL: http://host.docker.internal:9000
      AKOFLOW_UPLOAD_CONFIG: |
        destination: {driver: s3, bucket: test-bucket, prefix: "results/{upload_id}"}
        selection: {include: ["output/**"]}
        provenance: {workflow_id: my-workflow}
        hub: {url: "http://host.docker.internal:8787"}
    executable:
      delivery: {strategy: auto}
      source: {type: oci, reference: akoflow-uploader:local}
```

An upload can stand anywhere in a workflow: after the first step, in the middle as a checkpoint, or at the end.

## What the uploader can do

All options, with their defaults, are in [`upload.full.yaml`](akoflow-driver-uploader/examples/upload.full.yaml); the
[uploader's README](akoflow-driver-uploader/README.md) explains them.

### Store files in

| Destination | Notes |
|---|---|
| S3, and stores that speak S3 (Silo, MinIO) | large files go in parts, and an interrupted upload continues where it stopped; storage class and server-side encryption |
| Google Cloud Storage | can make the bucket; can use your own encryption key |
| Dataverse | makes a dataset or adds to one you have. It stays a **draft** unless you set `publish: true` or `DATAVERSE_PUBLISH=true`, which gives a permanent DOI |
| Folder | a local disk, NFS or a mounted volume |

### Choose files

* Everything, or by pattern (`include`, `exclude`), or by name (`files`: a named file must exist).
* A list that an activity writes while the workflow runs (`runtime_file`). It narrows your choice, adds to it, or replaces it.
* Never uploaded: what symbolic links point to, `.git`, credential files, and the uploader's own files.

### Choose the form

* **As they are** (default).
* **Values as typed JSON**: numbers and texts from a JSON file or the configuration. Large whole numbers and decimals are never rounded.
* **CSV and TSV tables**: with a description beside them (column types, units, missing values), only some columns, or as Parquet¹.
* **Archives**: zip, tar, tar.gz or tar.zst¹. The same files always give the same archive.
* **Compressed one by one**: gzip or Zstandard¹; files that wouldn't get smaller stay as they are.
* Zarr folders stay outside archives, so they can still be read in pieces.
* Dataverse gets no zip files, because it unpacks them. Use tar.gz there.

¹ Needs the bigger image: `docker build --build-arg WITH_OPTIONAL=1 -t akoflow-uploader:full .` in `akoflow-driver-uploader`.

### Keep the date of a run in AkôHub

A result that has its own creation date in it is a new file in every run, even when nothing else changed. Name the field that
holds the date, and runs share one stored file again:

```yaml
serialization: {per_run_fields: {"*.json": [metadata.generated_at]}}
```

* The stored file has the field blank (`""`). AkôHub, the manifest and `metadata_uploads.json` keep the value of every run, and
  AkôHub shows it beside the run. Your own file isn't changed.
* Putting the value back gives the run's own file, byte for byte. The uploader checks this before it uploads.
* It works for JSON files, for texts, numbers and true/false: a date, a run id, a duration. Each different value is stored once per
  upload, and files point to it.
* You name the fields, because the uploader can't tell the date of a run from a date that is a result.
* A date that is drawn into a picture has to be left out where the picture is made. The four drawing steps of
  [`earthquake-dataverse.yaml`](workflows/earthquake-dataverse.yaml) show how.

### Upload safely

* Every file gets a SHA-256. After the upload, the destination's own checksum is compared.
* Nothing is overwritten by default. An identical file is skipped; for a different one you choose `fail`, `skip` or `overwrite` (not
  on Dataverse).
* Files can be stored by content, so that equal files are stored once (`layout: content-addressed`; not on Dataverse).
* Several files at a time, repeated tries after network errors, and an error if a file changes while it is uploaded.
* **Dry run** (`--dry-run`) shows the plan and sends nothing. **`validate`** checks a configuration. **`verify`** checks an earlier
  upload again and finds damaged or missing files.
* Misspelled options are refused with a suggestion, and passwords in the configuration are refused: they belong in the environment.

### Keep records

* A **manifest** for each upload: every file, its SHA-256, where it is stored, how it was checked, and the settings. It is stored
  last, so a manifest at the destination means that the upload is complete.
* **`metadata_uploads.json`** in the workspace: the pointers of this upload and of the earlier uploads of the same run.
* If you want: a **BagIt** bag, and an **RO-Crate** description for other tools.

### Work with AkôHub

* Asks AkôHub before uploading, points to known files, and registers the rest afterwards.
* Uploads of one run belong together, so AkôHub shows the whole run with its checkpoints.
* If AkôHub can't be reached, the upload still works, with a warning. `required: true` makes it an error.
* A token, if your hub needs one.

The format is written down in the
[contract](akoflow-driver-uploader/docs/contracts/akoflow-metadata-uploads-v1.md), so that the real hub can use it too.

### On the command line

```bash
akoflow-upload --destination s3://bucket/folder --include "output/**"      # upload; also gs://… or a folder
akoflow-upload --config upload.yaml --set transfer.if_exists=skip          # settings from a file, one changed
akoflow-upload verify --manifest akoflow-upload-manifest.json --source-dir .
```

Exit codes: `0` done · `1` something failed · `2` wrong configuration · `3` no files chosen.

## What the workflow editor can do

* Opens a workflow YAML, shows its activities as a graph, and says what AkôFlow would refuse.
* Adds an upload after the activities you choose: normal or zipped; to S3, Google Cloud Storage or Dataverse (never zipped); all files
  or only some. It asks for what each destination needs. As long as the page is open, you can change or remove the upload.
* Leaves the rest of your file as it is, comments included, and gives you the new YAML to download or copy.
* Doesn't offer `per_run_fields` yet: add that line by hand.
* Works without installing anything and sends nothing anywhere. The YAML it makes contains your credentials: don't commit it.

## What the local AkôHub can do

* Pages for workflows, runs, uploads and files. A file's page shows every place where it is stored and every run that has it, with
  the dates of each run.
* The [API](akohub-local/README.md) that the uploader uses, with an optional token. One SQLite file holds everything.

## Good to know

* **AkôFlow can't start an activity that waits for two uploads**, because both leave files with the same names. Put uploads one after
  the other, or at the ends of the workflow.
* `DATAVERSE_PUBLISH=true` in the environment wins over `publish: false` in the configuration. Don't set it.
* **Never run `docker compose down -v`**: it erases the hub's data and everything in Silo. Without `-v` everything is kept.
* Tokens belong only in your local copy of a workflow, never in git.
* AkôHub's pointers are trusted in this alpha: nobody checks again that the stored file is still there.
* Uploads to real AWS and Google Cloud, server-side encryption and publishing on Dataverse are tested only with stand-ins.
