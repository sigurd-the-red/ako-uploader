# AkôFlow core integration

The uploader needs nothing from the daemon to work. Two integration points make it better.

## 1. Execution identifiers in every runtime (patch provided)

Kubernetes pods receive `AKOFLOW_RUN_ID` and `AKOFLOW_ACTIVITY_ID`
(`internal/provider/kubernetes/adapter.go`, `observedPodSpec`). The local runtime (native
processes and Docker) and the remote Docker runtime pass only the activity's own
`command.environment`, so an uploader running there cannot name its run.

`../akoflow-core-identity-env.patch` (against the provided `akoflow-main` snapshot):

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
