#!/usr/bin/env bash
# Re-runs the whole support-matrix audit. Read-only on the uploader repo:
# no bytecode, no pytest cache, scratch space under "${TMPDIR:-/tmp}/akoflow-audit".
set -u
AUDIT="$(cd "$(dirname "$0")" && pwd)"
export AKOFLOW_REPO="${AKOFLOW_REPO:-$(cd "$AUDIT/.." && pwd)}"
export PYTHONDONTWRITEBYTECODE=1
PY="${AUDIT_PYTHON:-python3.13}"
rm -rf "$AUDIT/results" "${TMPDIR:-/tmp}/akoflow-audit"/pytest "${TMPDIR:-/tmp}/akoflow-audit"/pytest-repo
mkdir -p "$AUDIT/results" "${TMPDIR:-/tmp}/akoflow-audit"

echo "== 1/2 audit suite (test_support_matrix.py)"
"$PY" -m pytest -p no:cacheprovider -q -rA --basetemp="${TMPDIR:-/tmp}/akoflow-audit"/pytest \
  --junitxml="$AUDIT/results/junit-audit.xml" "$AUDIT/test_support_matrix.py" "$@" \
  > "$AUDIT/results/pytest-audit.log" 2>&1
rc1=$?
tail -n 3 "$AUDIT/results/pytest-audit.log"

echo "== 2/2 repo test ids cited in SUPPORT-MATRIX.md (run from the repo, read-only)"
cd "$AKOFLOW_REPO" && "$PY" -m pytest -p no:cacheprovider -q -rA --basetemp="${TMPDIR:-/tmp}/akoflow-audit"/pytest-repo \
  --junitxml="$AUDIT/results/junit-repo.xml" \
  "tests/test_s3.py::test_multipart_composite_checksum_verified" \
  "tests/test_s3.py::test_interrupted_multipart_upload_resumes_in_next_run" \
  "tests/test_s3.py::test_stale_resume_state_starts_over" \
  "tests/test_s3.py::test_changed_file_does_not_resume_old_parts" \
  "tests/test_s3.py::test_sse_kms_and_storage_class" \
  "tests/test_s3.py::test_endpoint_without_conditional_writes" \
  "tests/test_gcs.py::test_composite_objects_verified_with_crc32c" \
  "tests/test_gcs.py::test_kms_key_passed" \
  "tests/test_dataverse.py::test_sha256_fixity_installations" \
  "tests/test_dataverse.py::test_publish_only_when_complete" \
  "tests/test_dataverse.py::test_identical_content_is_deduplicated_not_failed" \
  "tests/test_review_fixes.py::test_dataverse_published_version_contains_manifest" \
  "tests/test_metadata_uploads.py::test_reuse_released_file" \
  "tests/test_metadata_uploads.py::test_gcs_emulator_access_url" \
  "tests/test_metadata_uploads.py::test_s3_compatible_endpoint_without_credentials_in_urls" \
  "tests/test_pipeline.py::test_zip_packaging_keeps_zarr_loose" \
  "tests/test_pipeline.py::test_per_file_gzip_skips_incompressible" \
  "tests/test_dataverse.py::test_retry_reuses_dataset_and_skips_identical" \
  "tests/test_dataverse.py::test_dropped_connection_after_server_stored_file_creates_no_duplicate" \
  "tests/test_pipeline.py::test_column_selection_replaces_original_only_when_asked" \
  "tests/test_metadata_uploads.py::test_hub_prefer" \
  "tests/test_metadata_uploads.py::test_reuse_never_on_md5_installations" \
  "tests/test_gcs.py::test_transient_retried" \
  "tests/test_units.py" \
  > "$AUDIT/results/pytest-repo.log" 2>&1
rc2=$?
tail -n 3 "$AUDIT/results/pytest-repo.log"
echo "results: $AUDIT/results/*.jsonl, *.log, junit-*.xml"
exit $(( rc1 || rc2 ))
