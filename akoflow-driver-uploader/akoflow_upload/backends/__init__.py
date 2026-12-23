"""Backend factory: builds a backend from the validated configuration."""
from __future__ import annotations

from typing import Optional

from ..config import env_bool, render_template
from ..errors import UsageError
from .base import Backend, Capabilities, PutRequest, RemoteObject

MB = 1024 * 1024


def build_backend(config: dict, env: dict, *, context_vars: dict, log=None, clients: Optional[dict] = None) -> Backend:
    """``clients`` lets tests inject fake SDK clients: {"s3": client} / {"gcs": client, "gcs_exceptions": ns}."""
    dest = config["destination"]
    driver = dest["driver"]
    transfer = config["transfer"]
    enc = config["encryption"]
    clients = clients or {}
    if driver == "local":
        from .local import LocalBackend

        return LocalBackend(dest.get("path"))
    if driver == "s3":
        from .s3 import S3Backend

        return S3Backend(
            dest.get("bucket"), client=clients.get("s3"), endpoint_url=dest.get("endpoint_url") or env.get("AWS_ENDPOINT_URL"),
            region=dest.get("region") or env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION"),
            storage_class=dest.get("storage_class"), conditional_writes=dest.get("conditional_writes", True),
            addressing_style=dest.get("addressing_style"), sse=enc["server_side"], kms_key_id=enc["kms_key_id"],
            multipart_threshold=transfer["multipart_threshold_mb"] * MB, part_size=transfer["part_size_mb"] * MB,
            timeout=transfer["timeout_seconds"], log=log)
    if driver == "gcs":
        from .gcs import GCSBackend

        emulator = dest.get("emulator_host") or env.get("GCS_EMULATOR_HOST") or env.get("STORAGE_EMULATOR_HOST")
        if emulator and not emulator.startswith(("http://", "https://")):
            emulator = "http://" + emulator
        return GCSBackend(
            dest.get("bucket"), client=clients.get("gcs"), exceptions=clients.get("gcs_exceptions"),
            project=dest.get("project") or env.get("GCS_PROJECT") or env.get("GOOGLE_CLOUD_PROJECT"),
            chunk_size=transfer["part_size_mb"] * MB, kms_key_name=enc["kms_key_id"] if enc["server_side"] == "kms" else None,
            create_bucket=bool(dest.get("create_bucket")), emulator_host=emulator, env=env,
            timeout=transfer["timeout_seconds"], log=log)
    if driver == "dataverse":
        from .dataverse import DataverseBackend

        spec = dest.get("create_dataset")
        title = None
        if spec:
            if not isinstance(spec, dict):
                raise UsageError("destination.create_dataset must be a mapping")
            title = spec.get("title")
            suffix = spec.get("title_suffix", " (run {run_id|upload_id})")
            if title and suffix:
                title = title + render_template(suffix, context_vars, "destination.create_dataset.title_suffix")
        if config["transfer"]["if_exists"] == "overwrite":
            raise UsageError("transfer.if_exists: overwrite is not supported for Dataverse")
        return DataverseBackend(
            dest.get("base_url") or env.get("DATAVERSE_BASE_URL"), token=env.get("DATAVERSE_API_TOKEN"),
            dataset_pid=dest.get("dataset_pid") or env.get("DATAVERSE_DATASET_PID"), create_dataset=spec,
            publish=bool(dest.get("publish")) or env_bool(env.get("DATAVERSE_PUBLISH")),
            tab_ingest=bool(dest.get("tab_ingest")), timeout=transfer["timeout_seconds"],
            state_dir=transfer["state_dir"], title=title, run_id=context_vars.get("run_id"),
            workflow_id=context_vars.get("workflow_id"), activity_id=context_vars.get("activity_id"),
            retries=transfer["retries"], reuse_released_files=bool(dest.get("reuse_released_files")), log=log)
    raise UsageError(f"unknown driver {driver!r}")  # pragma: no cover - validated earlier


__all__ = ["build_backend", "Backend", "Capabilities", "PutRequest", "RemoteObject"]
