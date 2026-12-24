# AkôHub local

A small hub you run on your own machine to try out how AkôHub will store **pointers** to the data
of scientific workflow runs, before the real hub (<https://hub.akoflow.com>) gets the feature.

The AkôFlow uploader activity stores run outputs in S3, GCS, Dataverse or a local folder. Before it
uploads a file it asks the hub *"do you already know this SHA-256?"*. If the hub knows it, the file
is **not uploaded** again and the run points to the copy that already exists. If not, the file is
uploaded and the activity then registers its upload record with the hub. So the hub ends up knowing
every workflow, run and upload, and, for every SHA-256, where the bytes live.
**500 runs whose outputs only ever take 3 values store 3 files.**

The format and the API are fixed by the contract `akoflow-metadata-uploads-v1.md`
(`akoflow.upload-record/v1`, API in §6, pages in §7).

* Python standard library only: no `pip install`, no internet. Python 3.11 or newer.
* Data is a single SQLite file in the data folder.
* Pages at `http://localhost:8787/`, JSON API at `http://localhost:8787/api/v1`.

---------------------------------------------------------------------------------------------------

## Quick start on Windows (PowerShell)

Open **PowerShell** (Start menu → type `PowerShell` → Enter) and go to the folder that holds this
README (the folder with `akohub_local` in it), for example:

```powershell
cd C:\Users\<you>\Downloads\akohub-local
```

### Option A: with Python

1. Check that Python 3.11+ is installed:

   ```powershell
   python --version
   ```

   If this opens the Microsoft Store or says "not found", try `py --version` and use `py` instead of
   `python` in every command below.

2. Start the hub (leave this window open; it prints one line per request):

   ```powershell
   python -m akohub_local --port 8787 --data .\akohub-data
   ```

   You should see `pages: http://localhost:8787/`. Open that address in your browser.

3. Optional, to see the dedup picture without running workflows: start a **separate, throwaway**
   hub for the synthetic demo, because the hub has no delete function and demo records would
   otherwise stay mixed with your real ones. In a second PowerShell window (same folder):

   ```powershell
   python -m akohub_local --port 8790 --data .\akohub-demo-data
   ```

   and in a third one:

   ```powershell
   python -m akohub_local.demo --hub http://localhost:8790 --runs 500 --distinct 3
   ```

   Open <http://localhost:8790/>: the dashboard shows something like
   `1 500 file references · 3 files stored · 3.1 GB saved` (sizes are made up: no bytes are stored).
   When done, stop it with **Ctrl+C** and delete the `akohub-demo-data` folder.

4. Stop the hub with **Ctrl+C** in the first window. Your data stays in `.\akohub-data`
   (`akohub.sqlite3`). Deleting that folder erases the hub's whole pointer index; see
   [Deleting hub data](#deleting-hub-data) first.

### Option B: with Docker Desktop

Docker Desktop must be running (whale icon in the taskbar).

```powershell
docker build -t akohub-local:dev .
docker run -d --name akohub -p 127.0.0.1:8787:8787 -v akohub-data:/data akohub-local:dev
docker logs akohub
```

`-p 127.0.0.1:8787:8787` publishes the hub on this machine only (`localhost`). AkôFlow activity
containers still reach it at **`http://host.docker.internal:8787`**: on Docker Desktop (Windows and
macOS) `host.docker.internal` is forwarded to the host's own `localhost`. See
[Connecting AkôFlow upload activities](#connecting-akôflow-upload-activities) for a one-line check.

> **Note:** with `-p 8787:8787` (no `127.0.0.1:`), Docker publishes the port on **all** network
> interfaces. Without a token, anyone on your network (LAN, Wi-Fi) could then read and write the
> hub's API. Keep `127.0.0.1:` or set a token (below).

Open <http://localhost:8787/>.

To see the dedup picture without running workflows, use a **separate, throwaway** hub for the
synthetic demo (the hub has no delete function, so demo records sent to your real hub stay there
for good). `--rm` and the unnamed volume make Docker discard it, demo data included, when it stops:

```powershell
docker run -d --rm --name akohub-demo -p 127.0.0.1:8790:8787 akohub-local:dev
docker exec akohub-demo python -m akohub_local.demo --hub http://localhost:8787 --runs 500 --distinct 3
```

Open <http://localhost:8790/>, then `docker stop akohub-demo` when done (this deletes the demo hub
and its data; your real hub on port 8787 is not touched).

Everyday commands:

```powershell
docker stop akohub          # stop (data is kept in the volume "akohub-data")
docker start akohub         # start again
docker rm akohub            # remove the stopped container (data is still kept in the volume)
docker logs akohub          # what the hub printed
```

### Deleting hub data

The volume `akohub-data` **is** the hub's pointer index: which SHA-256 is stored where, and which
run referenced it. Deleting it cannot be undone. The files in S3, GCS or Dataverse are not
touched, but the hub forgets them, so later uploads of the same content upload it again and old
runs lose their links. Make a copy first, with the hub stopped (`docker stop akohub`) so the
SQLite database is not changing while it is copied:

```powershell
docker run --rm -v akohub-data:/data -v "${PWD}:/backup" python:3.12-slim tar czf /backup/akohub-backup.tar.gz -C /data .
```

Only then, with the container removed (`docker stop akohub` then `docker rm akohub`):

```powershell
docker volume rm akohub-data   # PERMANENT: deletes the hub database
```

The container runs as an unprivileged user (uid 10001) and keeps its database in the `/data`
volume.

### Optional: require a token

By default the API is open (it is a local tool). To require `Authorization: Bearer <token>` on every
`/api/v1` request except `/api/v1/health`, put the token in an environment variable and name that
variable with `--token-env`:

```powershell
$env:AKOHUB_TOKEN = "choose-a-long-random-string"
python -m akohub_local --port 8787 --data .\akohub-data --token-env AKOHUB_TOKEN
```

With Docker (arguments after the image name replace the defaults, so repeat `--host` and `--data`):

```powershell
docker run -d --name akohub -p 127.0.0.1:8787:8787 -v akohub-data:/data -e AKOHUB_TOKEN=choose-a-long-random-string `
  akohub-local:dev --host 0.0.0.0 --data /data --token-env AKOHUB_TOKEN
```

The demo sends the token automatically when `AKOHUB_TOKEN` is set in its window
(`--token-env` selects another variable). Pages never need the token.

---------------------------------------------------------------------------------------------------

## Connecting AkôFlow upload activities

Upload activities run inside containers, where `localhost` is the container itself. From a
container, the Windows machine is reachable as **`host.docker.internal`**, so configure the
uploader's `hub` section (contract §5) with:

```yaml
hub:
  url: http://host.docker.internal:8787
  token_env: AKOHUB_TOKEN        # only if you started the hub with --token-env
  reuse: true
  register: true
  prefer: same-driver
  required: false
  organization: local
```

* **Hub in Docker (option B):** published on `127.0.0.1:8787`; on Docker Desktop (Windows/macOS)
  containers reach it through `host.docker.internal`, so this works as is. (Docker Engine on
  Linux without Docker Desktop behaves differently; this README covers Docker Desktop.)
* **Hub with Python (option A):** the hub listens on `127.0.0.1` by default. If activities cannot
  connect (`connection refused` / timeout in the activity log), restart it with
  `--host 0.0.0.0`. Windows Firewall may then ask for permission: allow **Private networks** only.
  Listening on `0.0.0.0` (or publishing a Docker port on all interfaces) exposes the API to your
  network: without a token anyone there can read and write it, so set a token (above).

Quick check from a container:

```powershell
docker run --rm python:3.12-slim python -c "import urllib.request;print(urllib.request.urlopen('http://host.docker.internal:8787/api/v1/health').read())"
```

## Using it with the uploader

In the upload activity's config (the uploader's YAML), point `hub` at this machine and make sure the
workflow has an id (the hub files every upload under `provenance.workflow_id`):

```yaml
hub:
  url: http://host.docker.internal:8787
provenance:
  workflow_id: earthquake-dataverse   # required: the hub's /o/<org>/<workflow> page
```

Optional token: start the hub with `--token-env AKOHUB_TOKEN` (with `AKOHUB_TOKEN` set, see
[Optional: require a token](#optional-require-a-token)) and give the **activity** the same
environment variable `AKOHUB_TOKEN` with the same value (the uploader reads the variable named by
`hub.token_env`, so add `token_env: AKOHUB_TOKEN` under `hub:`, and it sends
`Authorization: Bearer <token>`). Never put the token itself in the YAML.

After a run, open <http://localhost:8787/>: the workflow appears under **Explore**, each upload
activity is a checkpoint on the run's **Data** tab, and files the hub already knew show as
**reused**. The activity's `metadata_uploads.json` reports `hub.status`, `reused` and `registered`.

---------------------------------------------------------------------------------------------------

## API summary (`/api/v1`, JSON) — contract §6

| Method & path | Body / answer |
|---|---|
| `GET /api/v1/health` | `{"status":"ok","version":"0.1.0"}` — never needs a token |
| `POST /api/v1/data/lookup` | `{"sha256":[hex, ...]}` (1..1000 lowercase hex) → `{"found":{hex:{"sha256","size","locations":[...]}}}`; unknown hashes are absent; locations oldest first: `{"uri","access_url","driver","public","storage","source","upload_id","run_key","registered_at"}` |
| `GET /api/v1/data/<sha256>` | the object above + `"references":[{"run_key","upload_id","path","stored"}]`, or 404. A reference also has `"per_run":{"sha256","values":{field: value}}` when that run's own file had, for example, its own date |
| `POST /api/v1/uploads` | an upload record (`akoflow.upload-record/v1`) → `201` (new) / `200` (same `upload_id` again: replaced) with `{"upload_id","run_key","registered","referenced"}`. Header `X-AkoHub-Organization` (default `local`) |
| `GET /api/v1/uploads/<upload_id>` | the stored record, exactly as posted |
| `GET /api/v1/runs/<run_key>` | `{"run_key","workflow_id","uploads":[records oldest first],"files":[latest entry per path]}`; in `files`, `per_run` holds the values themselves |
| `GET /api/v1/stats` | `{"workflows","runs","uploads","file_references","unique_files","bytes_referenced","bytes_stored"}` |

Errors are JSON `{"error": "...", "details": [...]}`: 400 invalid input (every problem listed, up to
50), 401 missing/wrong token, 404 unknown, 405 wrong method, 409 conflict, 411 no `Content-Length`,
413 body over 16 MiB, 415 not `application/json`.

Example (PowerShell):

```powershell
Invoke-RestMethod http://localhost:8787/api/v1/stats
Invoke-RestMethod -Method Post -Uri http://localhost:8787/api/v1/data/lookup -ContentType application/json `
  -Body '{"sha256":["e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"]}'
```

### Pages — contract §7

| Page | Shows |
|---|---|
| `/` | dedup headline (file references · files stored · bytes saved), totals (= `/api/v1/stats`), recent uploads, workflows |
| `/explore` | all workflows as cards |
| `/o/<org>/<workflow>` | the workflow's runs (100 per page) |
| `/o/<org>/<workflow>/runs/<run_key>` | **Data** tab: every upload/checkpoint in order with its source, manifest and files (uploaded/reused badge, size, SHA-256 with copy button, link, and values of this run such as the date); then the complete list (latest entry per path) |
| `/data/<sha256>` | all locations (oldest first) and every run that references it, with the values of that run |
| `/search?q=` | workflows, runs, upload ids, paths; a full SHA-256 jumps to its data page |

`access_url` values are links only when they are `http`/`https`; `file:`, `s3:`, `gs:`, `doi:` URIs are
shown as copyable text.

---------------------------------------------------------------------------------------------------

## How records are checked

Records come from activities, so they are treated as untrusted (contract §2 and §4): request bodies
up to 16 MiB, at most 20 000 files per record, `schema` exactly `akoflow.upload-record/v1`, ids
`[A-Za-z0-9._:@+=-]` (≤ 200 chars), `run_key` = `run_id` when `run_id` is set, timestamps with a time
zone, normalized workspace-relative paths (no `..`, no leading `/`, no `\`, no control characters,
≤ 1024 bytes, unique within a record), 64 lowercase hex SHA-256, integer sizes (one size per
SHA-256, also across records), roles/stored/verified from the contract's lists, URIs with schemes
`s3 gs https http doi file` only (lowercase, no userinfo, no fragment, valid percent-escapes,
query keys only `persistentId fileId versionId generation version`, ≤ 2048 bytes), `file:` only when
the pointer's driver is `local`, `access_url` only `http`/`https` and never signed (`X-Amz-*`,
`X-Goog-*`, `Signature`, `token` are refused), `source` keys as listed per driver, no secret-looking
keys (`secret`, `password`, `token`, `access_key`, …) in `source` or `storage`, `reused_from` only on
`stored: reused` and `verified: none` for `via: hub`, `contains` only on archives, `per_run_values`
a list of printable texts (≤ 2048 characters) and every position in a `per_run` inside that list.
Nothing in a record is ever fetched or executed.

---------------------------------------------------------------------------------------------------

## Differences from the real hub (hub.akoflow.com)

* **Only the data part.** No accounts, sign-in, publishing from AkôFlow Desktop, workflow
  definitions, versions (`/versions/<n>`), results/executions pages or the workflow SHA-256 card. The
  run page keeps the hub's tab idea, but only **Data** is active (Workflow/Executions are greyed out).
* **Runs are addressed by `run_key`** at `/o/<org>/<workflow>/runs/<run_key>` (contract §7), not by
  `/results/<n>/executions/<uuid>/runs/<run-id>/workflow`.
* **Workflows are created on first sight** of an upload record under its organization
  (`X-AkoHub-Organization` header, default `local`); there is no organization management.
* **Data views are new**: the real hub shows no file lists today.
* **Pages need no sign-in** and the API token is optional and single (one shared bearer token).
* **No bytes are stored** — only pointers. Locations are trusted as-is (contract alpha assumption):
  the hub never checks that a URI is reachable, readable or still there.
* **Stack**: Python standard library (`http.server`, `sqlite3`), server-rendered HTML with inline
  CSS/JS — not Next.js.

## Contract notes (choices where the contract is silent)

* `registered` in the `POST /uploads` answer = the number of locations this upload owns (the ones it
  registered first). It is therefore the same when the same record is posted again (§6 "same result").
* Re-posting an `upload_id` replaces the record but keeps its place in the order, so lookups stay
  "oldest first". A location only that upload owned and the new version no longer lists moves to the
  oldest other upload that lists it (as uploaded/already-present), else it disappears.
* A `run_key` belongs to one workflow: a record reusing a `run_key` of another workflow/organization
  is refused with 409 (the run API returns a single `workflow_id`). A SHA-256 posted with a size
  different from the known one is refused with 409.
* `unique_files` = SHA-256s with at least one location (the "files stored", matching `bytes_stored`).
  It counts **every** role, so it includes one upload manifest per upload: 500 demo runs give
  `unique_files = 503`. The dashboard headline therefore counts the roles the uploader deduplicates
  (`data`, `derived`, `archive`) and lists metadata/manifest references apart; `/api/v1/stats` stays
  as specified.
* Only `uploaded`/`already-present` files add locations (§6). A file `reused` via
  `dataverse-search` points to a real released Dataverse file, but the hub does not index it; a
  lookup for a SHA-256 that is only referenced this way is "not found".
* `file:` URIs are "local driver only": the driver is the file entry's `storage.driver` when present,
  else the record's `source.driver`, because a file reused through the hub carries the location (and
  storage) of another upload, possibly another driver.
* What only the record needs (`per_run` and the member list of an archive) is stored only there, not again
  with each file.
* Upload order within a run is `created_at`, then arrival order.

## Known limitations

* Single process, SQLite: fine for a local test bed (thousands of runs), not a production service.
* No deletion API, no pagination in the JSON API (a run returns every record), lookups ≤ 1000 hashes.
* Pages show at most 1 000 files per upload and 500 references per data object (the API returns all).
* The API has no CSRF/DNS-rebinding protection beyond requiring `Content-Type: application/json` on
  POSTs (browsers cannot send that cross-site without a CORS preflight, which the hub never allows);
  use a token if the hub listens on `0.0.0.0`.
* The Docker health check assumes port 8787 inside the container.

## Development

```powershell
python -m unittest discover -s tests -t .     # no pytest needed
python -m pytest -q                           # if pytest is installed
```

For parity checks, `akohub_local/validate.py` exports `validate_record(record) -> list[str]`: every
contract problem of an upload record (`[]` = valid); file-entry messages start with the entry's
index (`files[3].path ...`), so invalid entries can be dropped individually. It is standard library
only and has no side effects on import (the server uses `check_record`, which raises and caps the
list at 50 messages).

Layout: `akohub_local/validate.py` (contract rules), `store.py` (SQLite), `server.py` (HTTP + API),
`pages.py` (HTML), `demo.py` (synthetic data), `__main__.py` (command line).
