# Backup of unfinished work (2026-12-23)

Not the final push. `CLAUDE.md`, `workflows/`, `akoflow-driver-uploader/` and `akohub-local/` as they are now, without
`test-results/` and without the two git histories (they are in the hand-off zip). `backup-tools/` holds the scripts used for checking.

## Done
- Finding 5 fixed: `akoflow-driver-uploader/dev/collect-test-report.ps1`, tests in `tests/test_collector.py`.
- Workflow editor: `akoflow-driver-uploader/workflow-editor/` (open `index.html`; see its README). Its own tests pass;
  395 workflows it wrote were read the same way by a real AkôFlow server (built from akoflow-main.zip with Go 1.25).
- A real AkôFlow server ran a small two-step workflow here with local Docker (`backup-tools/akorun.py`).

## Left
1. Run workflows made by the editor with the real uploader: Silo and fake GCS (normal, zipped), mock Dataverse (normal).
2. Add `workflow-editor` to `akoflow-driver-uploader/.dockerignore`; mention it in that README, whose "297 tests" is outdated.
3. Run every suite again: editor, uploader, hub, `audit/run_audit.sh`.
4. `CLAUDE.md` is outdated for findings 1, 5 and 6 (see below).
5. Final push: new branch, no pull request, without `test-results/`, `BACKUP-NOTES.md` and `backup-tools/`.
Finding 1 waits for the owner's decision; nothing was implemented for it.

## Findings of CLAUDE.md, corrected
- 1: both PNGs differ only in a printed "Generated: ... UTC"; `gaps.json` also differs in 3 `risk_score` values. Ignoring JSON
  timestamps would save only 11.5 % of the re-uploaded data (PNGs are 86 %), so making the workflow deterministic is better.
- 6: 7 timeout lines, not 2: browsers open spare connections to the hub and send nothing. Harmless.

## Edge cases that break it (each one was run; none is fixed)
Important
1. Runs that finish together do not deduplicate: 6 parallel runs stored the same file 6 times (the lookup is before anyone registers).
2. An activity that waits for two uploads never starts: AkôFlow refuses to merge their `akoflow-upload-manifest.json` and
   `metadata_uploads.json`. Works if each upload has its own `provenance.manifest` and `provenance.metadata_uploads`.
3. More than about 10,000 loose files with the hub: all stored, then exit 1 (record over 8 MiB), nothing registered. Over 20,000
   always fails. Zipped works.
4. A known file is not stored in another bucket either: only a pointer to the first bucket, exit 0 (`prefer: same-driver`
   ignores bucket and endpoint).
5. Two Dataverse uploads in a chain with the same title and default `state_dir` share one draft dataset: conflict, exit 1.
6. `DATAVERSE_PUBLISH=true` in the environment publishes although the config says `publish: false` (seen with the mock).
7. `output/results[1].csv` in the selection uploads `output/results1.csv` instead, exit 0. `[[]` works; the editor writes it.
Silent or confusing
8. One mistyped pattern among several: exit 0, only a warning in the manifest.
9. Two uploads of a run with different `workflow_id`: the hub answers 409, only a WARNING, the second is not registered.
10. Accented workflow id with the hub: exit 2. 11. Malformed pattern (`a[]b`): Python traceback. 12. `bucket: 2026` without quotes: traceback.
13. "Everything" also uploads an earlier upload's manifest if it has another name (the editor leaves it out).
14. Fixed prefix without `{upload_id}`: a second run with other content fails. 15. A symlink in the outputs stops AkôFlow's next activity.
16. A line break in a file name: stored, not registered; a non-UTF-8 name is skipped. 17. Zipped and normal uploads do not deduplicate each other.
Fine: hub offline, a 1.3 GB file with 512 MiB of memory (zipped needs twice the disk), empty files, spaces, accents, `#?%`.
Not testable here: a real Dataverse, real AWS and Google Cloud.
