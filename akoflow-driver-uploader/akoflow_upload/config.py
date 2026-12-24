"""Configuration: defaults, loading, merging, validation.

Sources, lowest to highest precedence (every source is recorded in the manifest):

1. built-in defaults;
2. ``--config FILE`` (YAML or JSON; may be a file shipped in the workspace);
3. ``AKOFLOW_UPLOAD_CONFIG`` – inline YAML/JSON, convenient because AkôFlow activities
   receive configuration through ``command.environment``;
4. command-line flags (``--driver``, ``--destination``, ``--include``, ``--set a.b=c`` …).

Credentials are **never** read from configuration: keys that look like secrets are
rejected so they do not end up in workflow YAML, in AkôFlow's database or in manifests.
Backends take credentials from their standard environment/identity chains.
"""
from __future__ import annotations

import copy
import difflib
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from .errors import UsageError
from . import packaging
from .selection import Pattern

DEFAULTS: dict = {
    "destination": {
        "driver": None,          # local | s3 | gcs | dataverse
        "prefix": "",            # template: {workflow_id} {run_id} {activity_id} {upload_id} {date}
        # driver-specific keys are validated by the backend (see BACKEND_KEYS)
    },
    "source_dir": ".",
    "selection": {
        "include": [],
        "exclude": [],
        "files": [],
        "runtime_file": None,     # selection written by the activity at run time
        "runtime_mode": "restrict",  # restrict | extend | replace
        "runtime_optional": False,
        "allow_empty": False,
    },
    "values": {                   # scalar values -> typed JSON (akoflow.values/v1)
        "static": {},
        "from_files": [],         # JSON files written by the activity (flat objects)
        "output": "akoflow-values.json",
        "exact_floats": False,
    },
    "serialization": {
        "scalars": "json",        # only typed JSON is supported
        "tables": "original",     # original | csv-schema | parquet
        "preserve_original_files": True,
        "table_patterns": ["*.csv", "*.tsv"],
        "columns": {},            # {glob: [column, ...]}
        "units": {},              # {glob: {column: unit}}
        # {glob: [field, ...]}: JSON values that change with every run (a date): blank in the uploaded copy,
        # kept in the upload record / AkôHub, so equal results are one stored file
        "per_run_fields": {},
        "missing_values": ["", "NA", "N/A", "NaN", "null"],
        "parquet_compression": "zstd",
    },
    "packaging": {
        "archive": "none",        # none | zip | tar
        "compression": "none",    # none | auto | deflate | gzip | zstd
        "name": "data",           # archive base name
        "keep_loose": ["*.zarr"], # never archived (random access)
        "level": None,
    },
    "integrity": {
        "algorithm": "sha256",
        "verify_after_upload": True,
        "require_checksum": False,  # if true, size-only verification counts as failure
    },
    "transfer": {
        "if_exists": "fail",      # fail | skip | overwrite (identical content is always skipped)
        "layout": "path",         # path | content-addressed
        "cas_prefix": "cas",      # where content-addressed objects live (shared across runs)
        "workers": 4,
        "retries": 5,
        "timeout_seconds": 300,
        "multipart_threshold_mb": 64,
        "part_size_mb": 16,
        "resumable": True,
        "state_dir": ".akoflow-upload-state",
    },
    "provenance": {
        "manifest": "akoflow-upload-manifest.json",
        "upload_manifest": True,  # also store the manifest at the destination (written last)
        # run view (akoflow.metadata-uploads/v1) written at the workspace root after a complete
        # upload, together with .akoflow-uploads/<upload_id>.json; null/false disables both
        "metadata_uploads": "metadata_uploads.json",
        "activity_name": None,    # AKOFLOW_ACTIVITY_NAME wins when the runtime injects it
        # list (and inherit the run_key of) upload records found in .akoflow-uploads/ (checkpoints
        # upstream in the DAG); false: ignore them and start a fresh run_key
        "inherit_earlier_uploads": True,
        "workflow_id": None, "workflow_version": None, "run_id": None, "activity_id": None,
        "parameters": {},         # free-form execution parameters to record
        "bagit": False,           # lay the destination out as a BagIt bag (RFC 8493)
        "ro_crate": False,        # add ro-crate-metadata.json (RO-Crate 1.2)
        "title": None, "description": None, "authors": [], "license": None,
    },
    "hub": {                      # AkôHub (local API, contract akoflow.metadata-uploads/v1 §5)
        "url": None,              # null = hub disabled
        "token_env": "AKOHUB_TOKEN",  # name of the env var holding the bearer token (never the token)
        "reuse": True,            # look up SHA-256s first and do not upload known files
        "register": True,         # POST the upload record after a complete upload
        "prefer": "same-driver",  # same-driver | any
        "required": False,        # true: hub errors fail the activity
        "organization": "local",
    },
    "encryption": {
        "server_side": "none",    # none | aes256 | kms (S3); none | kms (GCS)
        "kms_key_id": None,       # key *identifier*, never key material
        "client_side": "none",    # client-side encryption is not implemented
    },
    "dry_run": False,
    "keep_staging": False,
}

BACKEND_KEYS = {
    "local": {"path"},
    "s3": {"bucket", "endpoint_url", "region", "storage_class", "conditional_writes", "addressing_style"},
    "gcs": {"bucket", "project", "create_bucket", "emulator_host"},
    "dataverse": {"base_url", "dataset_pid", "create_dataset", "publish", "tab_ingest", "reuse_released_files"},
}
COMMON_DEST_KEYS = {"driver", "prefix", "uri"}

ENUMS = {
    ("selection", "runtime_mode"): ("restrict", "extend", "replace"),
    ("serialization", "scalars"): ("json",),
    ("serialization", "tables"): ("original", "csv-schema", "parquet"),
    ("integrity", "algorithm"): ("sha256",),
    ("transfer", "if_exists"): ("fail", "skip", "overwrite"),
    ("transfer", "layout"): ("path", "content-addressed"),
    ("encryption", "server_side"): ("none", "aes256", "kms"),
    ("hub", "prefer"): ("same-driver", "any"),
    ("encryption", "client_side"): ("none",),
}

SECRET_KEY_RE = re.compile(
    r"(secret|password|passwd|token|api[_-]?key|access[_-]?key|private[_-]?key|credential|session[_-]?key)",
    re.IGNORECASE)
SECRET_ALLOWED = {"kms_key_id", "token_env"}  # identifiers of keys / env var names, not secrets

TEMPLATE_RE = re.compile(r"\{([a-z_|]+)\}")
TEMPLATE_VARS = {"workflow_id", "workflow_version", "run_id", "activity_id", "upload_id", "date"}


# --------------------------------------------------------------------------- loading
def parse_text(text: str, origin: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    try:
        if text.startswith("{"):
            data = json.loads(text)
        else:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
    except ImportError as exc:
        raise UsageError(f"{origin}: YAML needs PyYAML (pip install pyyaml), or give JSON") from exc
    except Exception as exc:  # noqa: BLE001 - yaml/json errors
        raise UsageError(f"{origin}: cannot parse configuration: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise UsageError(f"{origin}: configuration must be a mapping")
    if set(data) == {"upload"}:  # allow a top-level 'upload:' wrapper (activity-style)
        data = data["upload"] or {}
        if not isinstance(data, dict):
            raise UsageError(f"{origin}: 'upload' must be a mapping")
    return data


def load_file(path: str) -> tuple:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"cannot read configuration file {path}: {exc}") from exc
    import hashlib

    return parse_text(text, path), hashlib.sha256(text.encode("utf-8")).hexdigest()


def deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict) and key not in (
                "static", "parameters", "columns", "units", "per_run_fields", "create_dataset"):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def set_path(config: dict, dotted: str, raw_value: str) -> None:
    """Apply ``--set a.b.c=value``; the value is parsed as YAML/JSON scalar when possible."""
    keys = dotted.split(".")
    if not all(keys):
        raise UsageError(f"--set: invalid key '{dotted}'")
    try:
        import yaml  # type: ignore

        value = yaml.safe_load(raw_value)
    except Exception:  # noqa: BLE001
        value = raw_value
    node = config
    for key in keys[:-1]:
        node = node.setdefault(key, {})
        if not isinstance(node, dict):
            raise UsageError(f"--set: '{dotted}' goes through a non-mapping value")
    node[keys[-1]] = value


def parse_destination_uri(uri: str) -> dict:
    """``s3://bucket/prefix``, ``gs://bucket/prefix``, ``file:///abs/path`` or a plain path."""
    if uri.startswith("s3://"):
        bucket, _, prefix = uri[5:].partition("/")
        return {"driver": "s3", "bucket": bucket, "prefix": prefix}
    if uri.startswith("gs://"):
        bucket, _, prefix = uri[5:].partition("/")
        return {"driver": "gcs", "bucket": bucket, "prefix": prefix}
    if uri.startswith("file://"):
        return {"driver": "local", "path": uri[7:]}
    if "://" in uri:
        raise UsageError(f"unsupported destination URI {uri!r} (use s3://, gs://, file:// or the "
                         "configuration file for Dataverse)")
    return {"driver": "local", "path": uri}


# --------------------------------------------------------------------------- validation
def _check_secrets(node: Any, path: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if (isinstance(key, str) and SECRET_KEY_RE.search(key) and key not in SECRET_ALLOWED
                    and not here.startswith(("values.", "provenance.parameters.", "serialization.units.",
                                             "serialization.columns.", "serialization.per_run_fields."))):
                raise UsageError(
                    f"'{here}' looks like a secret. Credentials must not be written in the upload "
                    "configuration (it is stored in the workflow and in the manifest); provide them "
                    "through the backend's environment variables or workload identity instead")
            _check_secrets(value, here)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _check_secrets(item, f"{path}[{i}]")


def _unknown(section: str, given: set, known: set) -> None:
    for key in sorted(given - known):
        hint = difflib.get_close_matches(key, sorted(known), n=1)
        suggestion = f" (did you mean '{hint[0]}'?)" if hint else ""
        extra = ""
        if section == "selection" and key == "mode":
            extra = " - not needed: listing 'files' or 'include' already selects only those"
        raise UsageError(f"unknown option '{section}.{key}'{suggestion}{extra}")


def _expect(value: Any, kind, where: str) -> None:
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        names = kind.__name__ if isinstance(kind, type) else "/".join(k.__name__ for k in kind)
        raise UsageError(f"'{where}' must be {names}, got {type(value).__name__}: {value!r}")


def _check_per_run_fields(patterns: Any, provenance: dict) -> None:
    where = "serialization.per_run_fields"
    _expect(patterns, dict, where)
    for pattern, fields in patterns.items():
        _expect(pattern, str, f"{where} (file pattern)")
        Pattern(pattern)
        _expect(fields, list, f"{where}.{pattern}")
        if not fields:
            raise UsageError(f"'{where}.{pattern}' names no field")
        for field in fields:
            _expect(field, str, f"{where}.{pattern}[]")
            if not all(field.split(".")):
                raise UsageError(f"'{where}.{pattern}': {field!r} is not a field name (e.g. metadata.generated_at)")
            if SECRET_KEY_RE.search(field):
                raise UsageError(f"'{where}.{pattern}': '{field}' looks like a secret, and the values of these fields "
                                 "are kept in the upload record and in AkôHub; remove the secret from the file instead")
    if patterns and not provenance["upload_manifest"]:
        raise UsageError(f"{where} needs provenance.upload_manifest: true (without a stored manifest there is no "
                         "upload record either, so the values taken out of the files would be lost)")


def validate(config: dict) -> dict:
    """Validate a merged configuration; returns it (normalised) or raises UsageError."""
    _check_secrets(config)
    top_known = set(DEFAULTS)
    for key in config:
        if key not in top_known:
            hint = difflib.get_close_matches(key, sorted(top_known), n=1)
            raise UsageError(f"unknown option '{key}'" + (f" (did you mean '{hint[0]}'?)" if hint else ""))
    for section, defaults in DEFAULTS.items():
        if not isinstance(defaults, dict) or section == "destination":
            continue
        value = config.get(section)
        _expect(value, dict, section)
        _unknown(section, set(value), set(defaults))

    dest = config["destination"]
    _expect(dest, dict, "destination")
    driver = dest.get("driver")
    if driver is None:
        raise UsageError("destination.driver is required (local, s3, gcs or dataverse), "
                         "or pass --destination s3://… / gs://… / a local path")
    if driver not in BACKEND_KEYS:
        raise UsageError(f"destination.driver must be one of {sorted(BACKEND_KEYS)}, got {driver!r}")
    _unknown("destination", set(dest), COMMON_DEST_KEYS | BACKEND_KEYS[driver])
    _expect(dest.get("prefix", ""), str, "destination.prefix")
    check_template(dest.get("prefix", ""), "destination.prefix")

    for (section, key), allowed in ENUMS.items():
        if config[section][key] not in allowed:
            raise UsageError(f"'{section}.{key}' must be one of {list(allowed)}, got {config[section][key]!r}")

    sel = config["selection"]
    for key in ("include", "exclude", "files"):
        _expect(sel[key], list, f"selection.{key}")
        for item in sel[key]:
            _expect(item, str, f"selection.{key}[]")
    vals = config["values"]
    _expect(vals["static"], dict, "values.static")
    _expect(vals["from_files"], list, "values.from_files")
    ser = config["serialization"]
    _expect(ser["columns"], dict, "serialization.columns")
    _expect(ser["units"], dict, "serialization.units")
    _expect(ser["preserve_original_files"], bool, "serialization.preserve_original_files")
    _check_per_run_fields(ser["per_run_fields"], config["provenance"])
    if ser["tables"] == "parquet":
        from .convert import parquet_available

        if not parquet_available():
            raise UsageError("serialization.tables: parquet needs pyarrow, which is not installed "
                             "in this image (pip install pyarrow)")

    pkg = config["packaging"]
    packaging.validate(pkg["archive"], pkg["compression"])
    if config["destination"].get("driver") == "dataverse" and pkg["archive"] == "zip":
        raise UsageError("packaging.archive: zip cannot be used with Dataverse, which unpacks uploaded .zip "
                         "files; use packaging.archive: tar (e.g. with compression: gzip) instead")
    _expect(pkg["keep_loose"], list, "packaging.keep_loose")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(pkg["name"])):
        raise UsageError("packaging.name may only contain letters, digits, '.', '_' and '-'")

    tr = config["transfer"]
    for key in ("workers", "retries", "timeout_seconds", "multipart_threshold_mb", "part_size_mb"):
        _expect(tr[key], int, f"transfer.{key}")
        if tr[key] < 1:
            raise UsageError(f"transfer.{key} must be >= 1")
    if tr["part_size_mb"] < 5:
        raise UsageError("transfer.part_size_mb must be >= 5 (S3 minimum part size is 5 MiB)")
    if tr["layout"] == "content-addressed":
        if config["provenance"]["bagit"]:
            raise UsageError("provenance.bagit needs transfer.layout: path (a bag is a directory tree)")
        if driver == "dataverse":
            raise UsageError("transfer.layout: content-addressed is not supported by Dataverse "
                             "(datasets are file trees; Dataverse already rejects duplicate content)")
        if tr["if_exists"] == "overwrite":
            raise UsageError("content-addressed objects are immutable; if_exists: overwrite makes no sense")

    enc = config["encryption"]
    if enc["server_side"] == "kms" and not enc["kms_key_id"]:
        raise UsageError("encryption.server_side: kms needs encryption.kms_key_id")
    if enc["server_side"] != "none" and driver == "dataverse":
        raise UsageError("encryption.server_side is not available for Dataverse (configured by the "
                         "Dataverse installation's storage, not by uploaders)")
    if enc["server_side"] == "aes256" and driver == "gcs":
        raise UsageError("GCS always encrypts at rest with Google-managed keys; use server_side: kms "
                         "with a Cloud KMS key name for customer-managed keys")
    if enc["server_side"] != "none" and driver == "local":
        raise UsageError("encryption.server_side is not available for the local driver")

    prov = config["provenance"]
    if not re.fullmatch(r"[^/\\]+\.json", str(prov["manifest"])):
        raise UsageError("provenance.manifest must be a file name ending in .json (no directories)")
    _expect(prov["parameters"], dict, "provenance.parameters")
    if prov["metadata_uploads"] is False:
        prov["metadata_uploads"] = None
    if prov["metadata_uploads"] is not None:
        if not re.fullmatch(r"[^/\\]+\.json", str(prov["metadata_uploads"])) or prov["metadata_uploads"] in (
                ".json", "..json") or prov["metadata_uploads"] == prov["manifest"]:
            raise UsageError("provenance.metadata_uploads must be a file name ending in .json (no directories, "
                             "not the manifest's name), or null to disable it")
    _expect(prov["inherit_earlier_uploads"], bool, "provenance.inherit_earlier_uploads")
    if prov["activity_name"] is not None:
        _expect(prov["activity_name"], str, "provenance.activity_name")
    hub = config["hub"]
    if hub["url"] is not None:
        _expect(hub["url"], str, "hub.url")
        parts = urllib.parse.urlsplit(hub["url"])
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise UsageError("hub.url must be an http(s) URL, e.g. http://host.docker.internal:8787")
        if parts.username or parts.password or parts.query:
            raise UsageError("hub.url must not contain credentials or a query; the token is read from the "
                             "environment variable named by hub.token_env")
    if hub["token_env"] is not None:
        _expect(hub["token_env"], str, "hub.token_env")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", hub["token_env"]):
            raise UsageError("hub.token_env must be the NAME of an environment variable (e.g. AKOHUB_TOKEN), "
                             "never the token itself")
    for key in ("reuse", "register", "required"):
        _expect(hub[key], bool, f"hub.{key}")
    _expect(hub["organization"], str, "hub.organization")
    if "reuse_released_files" in dest:
        _expect(dest["reuse_released_files"], bool, "destination.reuse_released_files")
    return config


def check_template(template: str, where: str) -> None:
    for match in TEMPLATE_RE.finditer(template):
        for name in match.group(1).split("|"):
            if name not in TEMPLATE_VARS:
                raise UsageError(f"{where}: unknown template variable '{{{name}}}' "
                                 f"(available: {sorted(TEMPLATE_VARS)})")


def render_template(template: str, variables: dict, where: str) -> str:
    """``{run_id}``; ``{run_id|upload_id}`` uses the first variable that is available."""

    def substitute(match: re.Match) -> str:
        for name in match.group(1).split("|"):
            value = variables.get(name)
            if value:
                return str(value)
        raise UsageError(f"{where}: '{match.group(0)}' is not available in this execution "
                         "(set it in provenance.* or use a fallback such as {run_id|upload_id})")

    return TEMPLATE_RE.sub(substitute, template)


def resolve(file_config: Optional[dict], env_text: Optional[str], overrides: dict) -> dict:
    merged = copy.deepcopy(DEFAULTS)
    if file_config:
        merged = deep_merge(merged, file_config)
    if env_text:
        merged = deep_merge(merged, parse_text(env_text, "AKOFLOW_UPLOAD_CONFIG"))
    if overrides:
        merged = deep_merge(merged, overrides)
    return validate(merged)


def redacted(config: dict) -> dict:
    """Copy safe to record in a manifest (secrets were already refused by validate)."""
    return copy.deepcopy(config)


def env_bool(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


__all__ = ["DEFAULTS", "resolve", "validate", "load_file", "parse_text", "parse_destination_uri",
           "set_path", "render_template", "redacted", "env_bool"]
