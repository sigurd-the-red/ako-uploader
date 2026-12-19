# AkôFlow core integration

The uploader needs nothing from the daemon to work. Two integration points make it better.

## 1. Execution identifiers in every runtime (patch provided)

Kubernetes pods receive `AKOFLOW_RUN_ID` and `AKOFLOW_ACTIVITY_ID`
(`internal/provider/kubernetes/adapter.go`, `observedPodSpec`). The local runtime (native
processes and Docker) and the remote Docker runtime pass only the activity's own
`command.environment`, so an uploader running there cannot name its run.

`akoflow-core-data-locations.patch` (in this folder; against the provided `akoflow-main` snapshot, `git apply` checked) contains two changes. The first is the run identity environment:

* `internal/domain/execution/identity_environment.go` – `ActivityExecutionContext.IdentityEnvironment()`
  returns `AKOFLOW_RUN_ID`, `AKOFLOW_ACTIVITY_ID`, `AKOFLOW_WORKFLOW_ID`,
  `AKOFLOW_WORKFLOW_VERSION_ID` and `AKOFLOW_ATTEMPT` in a stable order;
* a unit test for it (`go test ./internal/domain/execution/` passes);
* `internal/provider/local/adapter.go` (native and Docker) and
  `internal/provider/remote/adapter.go` append these pairs **after** the activity
  environment (later `--env` wins, so a workflow cannot spoof them).

Not verified here: compiling the two adapter packages, because they need the Go 1.25
toolchain and third-party modules that were not available offline. Run
`go build ./... && go test ./internal/provider/...` before merging. Following
AGENTS.md, open an issue, use branch `AKO-<issue>`, and open a PR.

## 2. Registering uploaded locations (future)

The manifest lists, per object, the key, URI, version id and checksums. A daemon-side
step could read `akoflow-upload-manifest.json` from the activity's observed outputs and
register the URIs as data locations of the produced data objects. That belongs in the
daemon (application service + persistence), not in the container.

## Second change in the same patch: pointers into the run catalog (AkôHub)

> **Superseded.** The uploader now follows `akoflow.metadata-uploads/v1`
> (`docs/contracts/akoflow-metadata-uploads-v1.md`): it writes `.akoflow-uploads/<upload_id>.json`
> and `metadata_uploads.json` and talks to AkôHub directly. It no longer writes
> `akoflow-data-locations.json`, so the ingestion below must be reworked before the patch is used;
> the identity-environment part is unaffected.

The same patch makes the core ingest `akoflow-data-locations.json` (contract:
`docs/contracts/akoflow-data-locations-v1.md`) into the run's `data_locations`, so a
run published to AkôHub with "Files" selected carries durable pointers (s3://, gs://,
Dataverse DOI / datafile URL) next to each file's SHA-256. Covered runtimes: local
(native and Docker) and remote (SSH). Not yet: Kubernetes, Slurm. See the core guide
added by the patch: `docs/docs/guides/data/external-data-locations.md`.

Verification status: the parser, observers and remote reader compile and pass their Go
tests (Go 1.24, stdlib-only temporary module); the catalog SQL is checked against
`schema.sql` with SQLite; the `CatalogArtifacts` Go test and the full module build have
**not** run (Go 1.25 modules unavailable when this was written). Run `go test ./...` in
the core after applying.
