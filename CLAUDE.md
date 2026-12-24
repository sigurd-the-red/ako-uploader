# AkôFlow uploader alpha: handoff

## Goal
AkôHub (hub.akoflow.com) stores workflows and metadata but is too small for data. The uploader
activity stores data in S3, GCS or Dataverse and registers SHA-256 -> link pointers with the hub.
Before uploading it asks the hub for each SHA-256; a known file is only pointed to.
Target: 500 runs whose outputs take 3 distinct values store 3 files. Checkpoints can go anywhere.

## Folders
- `README.md` everything the uploader, the editor and the local hub can do; `TESTING.md` how to test all of it. Every `sh`
  command in it was run; keep both in step with the code
- `akoflow-driver-uploader/` uploader (Python, git history included). Start with `README.md`, `docs/DESIGN.md`.
  - `docs/contracts/akoflow-metadata-uploads-v1.md` file format + hub API contract (source of truth)
  - `docs/akoflow-core-data-locations.patch` Go core patch, NOT applied in the tested AkôFlow
  - `dev/compose.yaml` test stack; `dev/collect-test-report.ps1` report collector
  - `workflow-editor/` page that adds an upload to a workflow YAML: open `index.html` in a browser, see its `README.md`
- `akohub-local/` local stand-in for the hub (Python stdlib + SQLite)
- `workflows/` the three test workflows (token is a placeholder)
- `test-results/test-report.zip` logs of 8 runs, hub database, workspaces' metadata, fake GCS objects,
  4 Dataverse dataset downloads. Most .txt files are UTF-16.
- `test-results/silo-export.zip` every object in Silo (paths use backslashes)

The AkôFlow core source (`akoflow-main.zip`) is not included; it is needed only for the Go patch.

## Test of 2026-12-21 (times UTC)
All 8 runs succeeded (3x S3, 3x GCS, 2x earthquake/Dataverse). The SHA-256 of every stored object in
Silo (16), fake GCS (12) and Dataverse (26 distinct) matches the hub database.

### Findings, most important first
1. **Timestamps inside outputs defeat deduplication (solved).** Between the two
   earthquake runs, `aftershocks`, `anomalies`, `hazard`, `patterns` and `zones` .json differ ONLY in
   `metadata.generated_at`. `gaps.json` also differs in day counts computed from "now" and in 3
   `risk_score` values. `earthquakes.png` and `aftershocks.png` differ only in the "Generated: ... UTC"
   they print; `gaps.png`, `hazard.png` and `catalog.csv` were identical and reused. Ignoring the JSON
   timestamps would save only 11.5 % of the data uploaded again; the two PNGs are 86 %.
   The dates come from the workflow's own scripts, not from AkôFlow, and no result file holds a run id.
   Decision of the owner: the uploader takes the date out of the stored copy and AkôHub keeps it. Done with
   `serialization.per_run_fields` (uploader README, "Dates and other values that change with every run";
   contract §4 `per_run`); `workflows/earthquake-dataverse.yaml` uses it. Keep it opt-in: the uploader cannot
   tell a run's date from a date that is a result. It needs a rebuilt uploader image (an older one refuses the option).
   Pictures: the four drawing steps of that workflow leave out the line with the date (`sed` in front of `python -`;
   the image is not changed, so it also works where images are read-only, as with Slurm). In two real runs the second
   `publish-results` uploaded only its two records. Still new sometimes: `gaps.json` (165 day counts up to "now", each going
   up at its own time of day, so it can change within minutes) and, on another day, `gaps.png` (risks computed from them).
   Those are results, so leave them.
2. **The runs used an uploader image older than this source.** Commit 7e679cd (schema descriptions
   looked up in the hub) makes a second lookup per upload when a table schema exists; the hub log shows
   exactly one lookup in every upload. So `*.resource.json` being uploaded each time is expected from
   the old image. Rebuild and re-test before changing code:
   `cd akoflow-driver-uploader/dev && docker compose --profile build build uploader-image`
3. **GCS was barely exercised.** `workflows/uploader-gcs-demo.yaml` has `hub.reuse: false`, but the runs did
   lookups, so an older copy of the workflow was imported. The data files were pointed to in Silo; only
   manifests, RO-Crates and schema descriptions reached GCS. Re-import under a NEW name and re-run.
4. `run_id`/`activity_id` are null in all records: the core patch is not applied. `run_key` grouping worked.
5. Fixed: `collect-test-report.ps1` could not list/copy Silo objects, because the Silo image has no `sed`.
   It now needs only `sh` and `mcli`, and says so when a step fails. Tested with PowerShell 7 on Linux, not yet
   with Windows PowerShell 5.1. (silo-export.zip was made with `mcli mirror local/test-bucket /out/test-bucket`.)
6. Seven "Request timed out" lines in the akohub log; no run failed. Harmless: browsers open spare connections
   to the hub's pages and send nothing on them, so the hub closes them after 60 s.

## AkôFlow facts that cost time before
- An omitted `memoryLimit` means 16 MiB (exit 137). Always set it.
- Importing a workflow whose name already exists is refused; change `name`.
- Activities run as root, without an image ENTRYPOINT, and need `sh` in the image. Do not "fix" that.
- Activities reach host services at `http://host.docker.internal:<port>`.
- Dataverse unpacks .zip uploads, so the uploader refuses zip there; use tar.gz.

## Rules
- Never put tokens in chat, config or git. `DATAVERSE_API_TOKEN` goes only in the local workflow copy.
- Keep `publish: false`: publishing mints permanent DOIs.
- Never run `docker compose down -v`: it erases the hub index and Silo.
- Accepted for the alpha: hub pointers are not re-checked (reachable, readable, not deleted).

## Tests
`cd akoflow-driver-uploader && python -m pytest -q` (Windows: run in Docker, see README) and
`audit/run_audit.sh`; `cd akohub-local && python -m pytest -q`; and `node --test` in
`akoflow-driver-uploader/workflow-editor`. S3/GCS tests use in-memory fakes and
Dataverse a mock. The Go core has never been fully built with the patch; its catalog test never ran.
Parquet and zstd ran for the first time on 2026-12-24 (bigger
image, `TESTING.md` step 23). Never run against real AWS or Google Cloud.
