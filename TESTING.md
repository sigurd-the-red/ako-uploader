# Test everything the uploader can do

Do you only want to upload a workflow's results? [HOW-TO-UPLOAD.md](HOW-TO-UPLOAD.md) is much shorter.

A step-by-step guide for Windows with Docker Desktop. You need nothing else: no Python, no Node.
Steps 1 to 23 and 28 stay on your own computer. Step 24 uses demo.dataverse.org, step 25 AkôFlow, step 26 your
browser. Each step says what you should see.

* `powershell` blocks go into PowerShell; `sh` blocks go into the **test window** you open in step 0.
* The steps build on each other a little, so go from top to bottom. Every upload ends with its exit code:
  `0` done, `1` something failed, `2` wrong configuration, `3` no files chosen.

## 0. Prepare

Get this branch, build the uploader's image, and start the test stack (AkôHub, Silo as S3, a stand-in for
Google Cloud Storage). Data from earlier tests is kept.

```powershell
git clone -b claude/pictures-without-dates https://github.com/sigurd-the-red/ako-uploader.git
```

```powershell
cd ako-uploader/akoflow-driver-uploader/dev
```

```powershell
docker compose --profile build build uploader-image
```

```powershell
docker compose up -d --build
```

```powershell
docker compose ps
```

`akohub` and `silo` should say *healthy* after a few seconds. Now open the **test window**. The files you make
in it are in the folder `ako-test` in your user folder, so you can also look at them in Explorer.

```powershell
mkdir "$HOME\ako-test" -Force
```

```powershell
docker run -it --rm -v "${HOME}\ako-test:/work" -w /work akoflow-uploader:local bash
```

Paste this into the test window. It sets the test passwords of the local stack, and makes small test files
and a shortcut, `up`, that uploads the folder `data` and prints the exit code.

```sh
export AWS_ACCESS_KEY_ID=akoflowtest AWS_SECRET_ACCESS_KEY=akoflowtest123 AWS_REGION=us-east-1
export AWS_ENDPOINT_URL=http://host.docker.internal:9000 GCS_EMULATOR_HOST=http://host.docker.internal:4443
export AKOFLOW_WORKFLOW_ID=uploader-test NOW=$(date +%s)
mkdir -p data/tmp data/field.zarr
printf 'station,temperature\nA,281.5\nB,279.25\nC,NA\n' > data/table.csv
printf '{"iterations": 1000, "seed": 9007199254740993, "error": 0.00012}\n' > data/metrics.json
seq 1 20000 > data/numbers.txt
seq 1 500 > data/field.zarr/0.0
head -c 50000 /dev/urandom > data/noise.bin
echo scratch > data/tmp/scratch.tmp
up() { akoflow-upload --include "data/**" "$@"; echo "exit code $?"; }
find data -type f | wc -l
```

You should see `6`, the number of test files.

## Basics

### 1. Upload to a folder

```sh
up --destination out/basic
```

You should see `uploaded=6`, `verified_by_checksum=6` and `exit code 0`.

The files are in the folder `ako-test\out\basic`. `akoflow-upload-manifest.json` beside them says what was uploaded, with the SHA-256 of each file.

### 2. Check an upload later, and find a damaged file

```sh
akoflow-upload verify --manifest akoflow-upload-manifest.json --source-dir .; echo "exit code $?"
echo damaged >> out/basic/data/table.csv
akoflow-upload verify --manifest akoflow-upload-manifest.json; echo "exit code $?"
```

You should see `0 problem(s)` with `exit code 0`, then `1 problem(s)` with `exit code 1`.

### 3. Dry run: see the plan, send nothing

```sh
up --destination out/dry --dry-run
ls out/dry
```

You should see `DRY RUN - nothing is uploaded`, `planned` and, because the folder was never made,
`No such file or directory`.

### 4. Mistakes in the configuration are refused

A valid one, a misspelled option, and a password in the configuration:

```sh
akoflow-upload validate --destination s3://test-bucket/x; echo "exit code $?"
akoflow-upload validate --destination out/x --set transfer.if_exist=skip; echo "exit code $?"
akoflow-upload validate --destination out/x --set destination.password=abc; echo "exit code $?"
```

You should see `Configuration is valid`, then `did you mean` and a refusal, both with `exit code 2`.

## Choosing files

### 5. Patterns, single files, folders

```sh
up --destination out/patterns --exclude "*.tmp" --exclude "*.zarr"
akoflow-upload --destination out/files --file data/table.csv --file data/field.zarr; echo "exit code $?"
akoflow-upload --destination out/files2 --file data/table.csv --file data/missing.csv; echo "exit code $?"
```

You should see `uploaded=4`, then `uploaded=2`, then an error about `data/missing.csv`: a file you name must exist.

### 6. A list written while the workflow runs

An activity can write a list of files. It narrows the choice (`restrict`), adds to it (`extend`) or replaces it.

```sh
echo hello > extra.txt; printf 'data/table.csv\nextra.txt\n' > keep.txt
up --destination out/restrict --runtime-selection keep.txt
up --destination out/extend --runtime-selection keep.txt --set selection.runtime_mode=extend
up --destination out/replace --runtime-selection keep.txt --set selection.runtime_mode=replace
```

You should see `uploaded=1`, `uploaded=7` and `uploaded=2`.

### 7. No files chosen

```sh
akoflow-upload --destination out/none --include "nothing/**"; echo "exit code $?"
akoflow-upload --destination out/none --include "nothing/**" --allow-empty; echo "exit code $?"
```

You should see `exit code 3`, then `exit code 0`.

## Formats

### 8. Values as typed JSON

```sh
akoflow-upload --destination out/values --file data/table.csv --set values.from_files=[data/metrics.json] --set "values.static={model: v2}"
cat out/values/akoflow-values.json
```

You should see `"value": "9007199254740993"`: big whole numbers are text, because many programs would round them.

### 9. A description beside each table, with units

```sh
akoflow-upload --destination out/schema --file data/table.csv --set serialization.tables=csv-schema --set "serialization.units={'*.csv': {temperature: K}}"
cat out/schema/data/table.csv.resource.json
```

You should see `"unit": "K"` and `"akoflow:rows": 3`.

### 10. Only some columns

```sh
akoflow-upload --destination out/columns --file data/table.csv --set "serialization.columns={'*.csv': [station]}"
cat out/columns/data/table.columns.csv; ls out/columns/data
```

You should see `table.columns.csv` with one column, and the untouched `table.csv` beside it.

### 11. Zip, tar.gz, and files compressed one by one

```sh
up --destination out/zip --set packaging.archive=zip --set packaging.compression=auto
python -m zipfile -l out/zip/data.zip
up --destination out/tar --set packaging.archive=tar --set packaging.compression=gzip
python -m tarfile -l out/tar/data.tar.gz
up --destination out/gzip --set packaging.compression=gzip
find out/zip out/tar out/gzip -type f | sort
```

You should see `out/zip/data.zip`, `out/tar/data.tar.gz` and `out/gzip/data/numbers.txt.gz`. `noise.bin` stays as it
is, because it can't get smaller. `field.zarr` is never put into an archive (`out/zip/data/field.zarr/0.0`).

## Uploading again

### 12. The same files, then a changed file

```sh
up --destination out/again | tail -1
up --destination out/again
echo 'D,300' >> data/table.csv
up --destination out/again
up --destination out/again --if-exists skip
up --destination out/again --if-exists overwrite
```

You should see, one after the other: `skipped_identical=6`; `conflict` with `exit code 1` (nothing is
overwritten by default); `skipped_existing=1`; `uploaded=1`.

### 13. Store equal files once, by their content

```sh
cp data/table.csv data/copy.csv
up --destination out/content --layout content-addressed
up --destination out/content --layout content-addressed
echo "stored objects: $(find out/content/cas -type f | wc -l)"; rm data/copy.csv
```

You should see `reused=7` in the second upload, and `stored objects: 6`: seven files, but two of them are equal.

## Records for people and other tools

### 14. BagIt and RO-Crate

```sh
up --destination out/bag --set provenance.bagit=true --set provenance.ro_crate=true --set "provenance.title=My test"
(cd out/bag && sha256sum -c manifest-sha256.txt && ls)
```

You should see `data/data/table.csv: OK`, `bagit.txt` and `ro-crate-metadata.json`.

## S3 and Google Cloud Storage

### 15. S3

```sh
up --destination s3://test-bucket/guide-$NOW
akoflow-upload verify --manifest akoflow-upload-manifest.json; echo "exit code $?"
```

You should see `uploaded=6`, `0 problem(s)` and `exit code 0`.

Look at the files on <http://localhost:9001> (user `akoflowtest`, password `akoflowtest123`).

### 16. A large file: in parts, interrupted, continued

The first upload is stopped on purpose after a few parts.

```sh
mkdir -p big; head -c 400000000 /dev/urandom > big/big.bin
akoflow-upload --destination s3://test-bucket/big-$NOW --file big/big.bin &
for i in $(seq 200); do grep -rqs '"3"' .akoflow-upload-state && break; sleep 0.1; done; kill -9 $!; wait
akoflow-upload --destination s3://test-bucket/big-$NOW --file big/big.bin; echo "exit code $?"; rm -r big
```

You should see `resuming multipart upload`, `parts already stored` and `exit code 0`.

### 17. Google Cloud Storage

```sh
up --destination gs://uploader-guide/guide-$NOW --set destination.create_bucket=true
akoflow-upload verify --manifest akoflow-upload-manifest.json; echo "exit code $?"
```

You should see `uploaded=6`, `0 problem(s)` and `exit code 0`.

The list of files:
<http://localhost:4443/storage/v1/b/uploader-guide/o>. The stand-in forgets everything when it stops.

## AkôHub

### 18. A file the hub knows is not uploaded again

The `rm` line in the middle makes the second upload a new run.

```sh
hub() { up --set hub.url=http://host.docker.internal:8787 "$@"; }
head -c 50000 /dev/urandom > data/noise.bin
hub --destination s3://test-bucket/hub-a-$NOW
rm -r .akoflow-uploads metadata_uploads.json
hub --destination s3://test-bucket/hub-b-$NOW
```

You should see `registered` after the first upload, and `reused_hub=6` in the second: only its manifest is uploaded.

Open <http://localhost:8787>, choose `uploader-test`, and click a file to see every run that points to it.

### 19. Several uploads in one run

A workflow can upload in the middle and at the end. The last upload lists the earlier ones:

```sh
echo more > data/more.txt
hub --destination s3://test-bucket/hub-c-$NOW --set provenance.activity_name=publish
python -c "import json; print('earlier uploads:', len(json.load(open('metadata_uploads.json'))['earlier_uploads']))"
rm data/more.txt
```

You should see `earlier uploads: 1`. In AkôHub both uploads are in the same run.

### 20. The hub can't be reached

```sh
up --destination out/nohub --set hub.url=http://host.docker.internal:9
up --destination out/nohub2 --set hub.url=http://host.docker.internal:9 --set hub.required=true
```

You should see `WARNING` with `exit code 0` (the data is safe, the hub just doesn't know it), then `exit code 1`.

### 21. A hub with a token

Start a second, protected hub for this step, in PowerShell:

```powershell
docker run -d --rm --name ako-hub-token -p 127.0.0.1:8790:8787 -e AKOHUB_TOKEN=only-a-test akohub-local:dev --host 0.0.0.0 --port 8787 --data /data --token-env AKOHUB_TOKEN
```

```sh
up --destination out/token1 --set hub.url=http://host.docker.internal:8790 --set hub.required=true
AKOHUB_TOKEN=only-a-test up --destination out/token2 --set hub.url=http://host.docker.internal:8790 --set hub.required=true
```

You should see `401` with `exit code 1`, then `registered` with `exit code 0`. Stop that hub:

```powershell
docker stop ako-hub-token
```

## Protection

### 22. Links are not followed, `.git` is never uploaded

```sh
mkdir -p /tmp/links/data/.git; cd /tmp/links; echo a > data/a.txt; echo secret > data/.git/config; ln -s /etc/passwd data/link.txt
up --destination /work/out/safe; cd /work
```

You should see `uploaded=1` and `symbolic link`: only `a.txt` is uploaded.

## The bigger image

### 23. Parquet and Zstandard

These need two more libraries. In a second PowerShell window, in the same `dev` folder:

```powershell
docker build --build-arg WITH_OPTIONAL=1 -t akoflow-uploader:full ..
```

```powershell
docker run -it --rm -v "${HOME}\ako-test:/work" -w /work akoflow-uploader:full bash
```

```sh
akoflow-upload --destination out/parquet --file data/table.csv --set serialization.tables=parquet; echo "exit code $?"
python -c "import pyarrow.parquet as p; print(p.read_table('out/parquet/data/table.parquet'))"
akoflow-upload --destination out/zstd --file data --set packaging.archive=tar --set packaging.compression=zstd; echo "exit code $?"
ls out/zstd
```

You should see `temperature: double`, `exit code 0` and `data.tar.zst`. Close this second window; go on in the first.

## Dataverse

### 24. A draft on demo.dataverse.org

You need an API token (demo.dataverse.org: your name, *API Token*). Paste this line, press Enter, then paste the token
and press Enter. The token isn't shown and isn't stored anywhere.

```sh
stty -echo; printf 'API token: '; read DATAVERSE_API_TOKEN; stty echo; export DATAVERSE_API_TOKEN
```

Replace `akotesting` if your collection has another name. `publish: false` keeps the dataset a draft; don't change it,
because publishing gives a permanent DOI.

```sh
cat > dataverse.yaml <<'END'
destination:
  driver: dataverse
  base_url: https://demo.dataverse.org
  publish: false
  create_dataset:
    dataverse: akotesting
    title: Uploader test (can be deleted)
    authors: [{name: "Test, Uploader"}]
    contacts: [{name: Tester, email: nobody@example.org}]
    description: A test of the AkoFlow uploader.
selection: {files: [data/table.csv, data/numbers.txt]}
END
akoflow-upload --config dataverse.yaml; echo "exit code $?"
```

You should see `created dataset doi:`, `uploaded=2` and `exit code 0`.

Now the same upload again, then a zip, then a tar.gz:

```sh
akoflow-upload --config dataverse.yaml; echo "exit code $?"
akoflow-upload --config dataverse.yaml --set packaging.archive=zip; echo "exit code $?"
akoflow-upload --config dataverse.yaml --set packaging.archive=tar --set packaging.compression=gzip; echo "exit code $?"
```

You should see `reusing draft dataset` with `skipped_identical=2`, then `cannot be used with Dataverse` with `exit code 2`
(Dataverse would unpack the zip), then `uploaded=1`.

A dataset that exists already, here the draft you just made:

```sh
PID=$(python -c "import json; print(json.load(open('metadata_uploads.json'))['source']['dataset_pid'])"); echo "$PID"
akoflow-upload --config dataverse.yaml --set destination.create_dataset=null --set destination.dataset_pid=$PID --set selection.files=[data/metrics.json]
```

You should see `uploaded=1`.

The draft is in your collection on <https://demo.dataverse.org>. Delete it there when you are done.

## In AkôFlow

### 25. The three test workflows

AkôFlow refuses a workflow name it already has, so give each file a new `name:` before every import. The workflows are in
the folder `workflows`.

1. **`uploader-s3-demo.yaml`** (a minute). Import it, run it, then once more under another name. In the second run, the logs of
   `checkpoint` and `publish` say `reused_hub`: the data was not uploaded again.
2. **`uploader-gcs-demo.yaml`** (a minute). It doesn't ask the hub (`reuse: false`), so its files are uploaded every time. See them on
   <http://localhost:4443/storage/v1/b/test-bucket/o>.
3. **`earthquake-dataverse.yaml`** (about 10 minutes). Put your API token in the two lines that say
   `PASTE-YOUR-API-TOKEN-HERE`, only in a local copy that you never commit. Run it twice. The log of the second
   `publish-results` says `reused_hub` for all results: only its two records are uploaded, about 35 kB. The pictures have no date in
   them. The `checkpoint` may upload `gaps.json` again: for 165 places it counts the days since the last strong earthquake, and one of
   these counts may just have gone up. On another day `gaps.png` is new too, because it shows risks computed from them.

After each run, look at it on <http://localhost:8787>: the uploads of the run, its files, and where each file is stored.

### 26. The workflow editor

1. Double-click `akoflow-driver-uploader\workflow-editor\index.html`.
2. **Choose a file**: `workflows\uploader-s3-demo.yaml`. You see its activities as a graph; click one to inspect it.
3. **Add upload**. Under *Upload after*, `analyse` is already chosen.
4. Choose **Dataverse**: *Zipped* can't be chosen any more. Press **Add to workflow**: the page says what is missing.
5. Choose **S3** and **Zipped**. Address, bucket and keys are already filled in: the page takes them from the uploads that this
   workflow has.
6. Under *Files*, choose **Only some files** and pick one or two, then **Add to workflow**. The graph has a new last step. As long as
   the page is open, you can change it (**Edit**) or take it out (**Remove**).
7. **Get the new YAML**: give the workflow a new name, then **Download YAML**. Import the file into AkôFlow and run it. Afterwards the
   zip is on <http://localhost:9001>, in `test-bucket`.

## Automatic tests

### 27. Let the tests run (optional)

In PowerShell, in the folder `ako-uploader`. Expect only *passed*, *skipped* and `fail 0`.

```powershell
docker run --rm -v "${PWD}:/repo" -w /repo/akoflow-driver-uploader python:3.12-slim sh -c "pip install -q -r requirements-dev.txt && python -m pytest -q"
```

```powershell
docker run --rm -v "${PWD}:/repo" -w /repo/akohub-local python:3.12-slim sh -c "pip install -q pytest && python -m pytest -q"
```

```powershell
docker run --rm -v "${PWD}:/repo" -w /repo/akoflow-driver-uploader/workflow-editor node:22-slim node --test
```

One hub test, `test_same_seed_is_idempotent_and_checkpoints_group`, fails now and then because of the clock. Run it again.

## Dates

### 28. The date of a run goes to AkôHub, not into the stored file

In the test window. `result` writes a result file with the time of now in it, as a workflow does in every run; `dated` uploads it
and names the field that holds the date.

```sh
result() { printf '{"metadata": {"generated_at": "%s"}, "answer": %s}\n' "$(date -u +%FT%TZ)" "$NOW" > data/result.json; cat data/result.json; }
dated() { akoflow-upload --file data/result.json --set "serialization.per_run_fields={'*.json': [metadata.generated_at]}" --set hub.url=http://host.docker.internal:8787 "$@"; echo "exit code $?"; }
result; dated --destination s3://test-bucket/day1-$NOW
sleep 2; rm -r .akoflow-uploads
result; dated --destination s3://test-bucket/day2-$NOW
grep -A 2 '"per_run_values"' metadata_uploads.json
```

You should see `uploaded=1` in the first run and `reused_hub=1` in the second, although its date is new. `"per_run_values"` has the
second date.

On <http://localhost:8787>, open `uploader-test` and click `data/result.json`: it is stored once, and each run has its own date.

What the stored file looks like:

```sh
dated --destination out/dated --set hub.reuse=false
cat out/dated/data/result.json data/result.json
```

You should see `"generated_at": ""` in the stored file, and the date still in your own file.

A picture with the date drawn into it can't be treated like this. Leave the date out where the picture is made, as the four
drawing steps of `workflows/earthquake-dataverse.yaml` do.

## What you can't test at home

* **Server-side encryption** (`encryption.server_side`): the local Silo has no key service and refuses it. It needs AWS or Google Cloud.
* **Publishing on Dataverse** (`publish: true`) gives a permanent DOI, and **`reuse_released_files`** needs published files.
* **AWS and Google Cloud themselves.** Silo and the stand-in behave alike, but they aren't the same.

## Clean up

Type `exit` in the test window. Delete the folder `ako-test` and the drafts on demo.dataverse.org. To stop the test stack, in the
`dev` folder:

```powershell
docker compose down
```

This keeps the hub's data and the files in Silo. **Never add `-v`**: that erases both.
