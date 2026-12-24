"""The local AkôHub's validation of upload records, mirrored exactly.

This is a copy of ``akohub_local/validate.py`` (akohub-local, contract
``akoflow-metadata-uploads-v1.md`` §2/§4): the uploader checks a record with the hub's own
rules before POSTing it, drops the file entries the hub would reject (with a warning) and
never sends a record the hub would refuse as a whole. Keep it in sync with the hub; the test
``tests/test_hub_validate_mirror.py`` compares the two files when the hub's checkout is present.
"""
from __future__ import annotations

import datetime as _dt
import re
import urllib.parse

RECORD_SCHEMA = "akoflow.upload-record/v1"
RUN_VIEW_SCHEMA = "akoflow.metadata-uploads/v1"

MAX_FILES = 20_000
MAX_CONTAINS = 10_000
MAX_LOOKUP = 1000
MAX_PATH_BYTES = 1024
MAX_URI_BYTES = 2048
MAX_TEXT = 2048
MAX_ERRORS = 50

SHA256_RE = re.compile(r"[0-9a-f]{64}")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,199}")
MEDIA_TYPE_RE = re.compile(r"[A-Za-z0-9!#$&^_.+-]{1,127}/[A-Za-z0-9!#$&^_.+-]{1,127}(\s*;[ -~]{0,255})?")
BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
SECRET_KEY_RE = re.compile(
    r"(secret|passw|token|credential|private|session|api[_-]?key|access[_-]?key|auth|signature|cookie)",
    re.IGNORECASE)
SIGNED_PARAM_RE = re.compile(r"^(x-amz-.*|x-goog-.*|signature|token)$", re.IGNORECASE)

ROLES = ("data", "metadata", "archive", "derived", "manifest")
STORED = ("uploaded", "already-present", "reused")
VERIFIED = ("checksum", "size", "none")
URI_SCHEMES = ("s3", "gs", "https", "http", "doi", "file")
QUERY_KEYS = ("persistentId", "fileId", "versionId", "generation", "version")
DRIVERS = ("s3", "gcs", "dataverse", "local")
REUSED_VIA = ("hub", "dataverse-search")
# §2 "source" keys per driver (no secrets, ever)
SOURCE_KEYS = {
    "s3": ("driver", "bucket", "endpoint", "region", "prefix", "layout"),
    "gcs": ("driver", "bucket", "endpoint", "prefix", "layout"),
    "dataverse": ("driver", "base_url", "dataset_pid", "dataset_state", "prefix"),
    "local": ("driver", "root", "prefix", "layout"),
}
FILE_REQUIRED = ("path", "sha256", "size", "role", "uri", "stored", "verified")


class ValidationError(Exception):
    """The input breaks the contract. ``errors`` lists the problems."""

    def __init__(self, errors):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class _Errors:
    """Collects every error message (no cap: callers decide how many to show)."""

    def __init__(self):
        self.items = []

    def add(self, message):
        self.items.append(message)


# --------------------------------------------------------------------------- scalars
def is_sha256(value) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def is_id(value) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _printable(value: str) -> bool:
    return not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def valid_path(path) -> bool:
    """Workspace-relative, normalized POSIX path (§4 / data-locations rules)."""
    if not isinstance(path, str) or not path or len(path.encode("utf-8", "surrogatepass")) > MAX_PATH_BYTES:
        return False
    if path.startswith("/") or "\\" in path or not _printable(path):
        return False
    if re.match(r"^[A-Za-z]:", path):  # Windows drive letter: not relative
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def parse_timestamp(value):
    """ISO 8601 timestamp with a time zone -> normalized UTC ``YYYY-MM-DDTHH:MM:SS.ffffffZ``
    (fixed width, so the strings sort chronologically)."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        parsed = parsed.astimezone(_dt.timezone.utc)
    except (OverflowError, ValueError):
        return None
    return parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _url_problem(value, *, schemes, what, file_allowed=False, signed_check=False):
    """Return a message describing why ``value`` is not an acceptable URI, or None."""
    if not isinstance(value, str) or not value:
        return f"{what} must be a non-empty string"
    if len(value.encode("utf-8", "surrogatepass")) > MAX_URI_BYTES:
        return f"{what} exceeds {MAX_URI_BYTES} bytes"
    if any(ch.isspace() for ch in value) or not _printable(value):
        return f"{what} contains whitespace or control characters (must be percent-encoded)"
    if BAD_PERCENT_RE.search(value):
        return f"{what} has an invalid percent-escape"
    scheme = value.split(":", 1)[0] if ":" in value else ""
    if scheme not in schemes:
        return f"{what} scheme {scheme!r} is not allowed (allowed: {', '.join(schemes)}; lowercase)"
    if scheme == "file" and not file_allowed:
        return f"{what}: file: URIs are allowed only for the local driver"
    if "#" in value:
        return f"{what} must not contain a fragment"
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return f"{what} is not a valid URI"
    if "@" in parts.netloc:
        return f"{what} must not contain userinfo (user:password@)"
    if scheme in ("s3", "gs", "http", "https") and not parts.netloc:
        return f"{what} has no host/bucket"
    if scheme in ("http", "https"):
        try:
            parts.port  # noqa: B018  (raises on a bad port)
        except ValueError:
            return f"{what} has an invalid port"
    if scheme == "doi" and not (parts.path.startswith("10.") and "/" in parts.path):
        return f"{what} is not a DOI (doi:10.<prefix>/<suffix>)"
    if scheme == "file" and parts.netloc not in ("", "localhost"):
        return f"{what}: file: URIs must not name a remote host"
    if parts.query:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if signed_check and any(SIGNED_PARAM_RE.match(key) for key, _ in pairs):
            return f"{what} looks like a signed/presigned URL (X-Amz-*, X-Goog-*, Signature, token)"
        bad = sorted({key for key, _ in pairs if key not in QUERY_KEYS})
        if bad or not pairs:
            return f"{what} has query keys {bad or [parts.query]} (allowed: {', '.join(QUERY_KEYS)})"
    return None


def _check_flat_object(obj, where, errors, *, allowed=None):
    """A JSON object of scalars with no secret-looking keys."""
    if not isinstance(obj, dict):
        errors.add(f"{where} must be an object")
        return
    if len(obj) > 64:
        errors.add(f"{where} has too many keys")
        return
    for key, value in obj.items():
        if SECRET_KEY_RE.search(key):
            errors.add(f"{where}.{key}: secret-looking keys are not allowed (no secrets, ever)")
        elif allowed is not None and key not in allowed:
            errors.add(f"{where}.{key} is not a known key (allowed: {', '.join(allowed)})")
        elif value is not None and not isinstance(value, (str, int, float, bool)):
            errors.add(f"{where}.{key} must be a scalar")
        elif isinstance(value, str) and (len(value) > MAX_TEXT or not _printable(value)):
            errors.add(f"{where}.{key} is too long or contains control characters")


def _opt_text(record, key, errors, where="", max_len=200):
    value = record.get(key)
    if value is not None and (not isinstance(value, str) or not value or len(value) > max_len
                              or not _printable(value)):
        errors.add(f"{where}{key} must be null or a non-empty printable string (<= {max_len} chars)")


# --------------------------------------------------------------------------- record
def _check_source(source, errors):
    if not isinstance(source, dict):
        errors.add("source must be an object")
        return None
    driver = source.get("driver")
    if driver not in DRIVERS:
        errors.add(f"source.driver must be one of {', '.join(DRIVERS)}")
        _check_flat_object(source, "source", errors)
        return None
    _check_flat_object(source, "source", errors, allowed=SOURCE_KEYS[driver])
    for key in ("endpoint", "base_url"):
        value = source.get(key)
        if value is not None:
            problem = _url_problem(value, schemes=("http", "https"), what=f"source.{key}")
            if problem is None and urllib.parse.urlsplit(value).query:
                problem = f"source.{key} must not have a query string"
            if problem:
                errors.add(problem)
    if driver == "dataverse" and source.get("dataset_state") not in (None, "draft", "released"):
        errors.add("source.dataset_state must be draft or released")
    return driver


def _check_per_run(per_run, where, errors, value_count):
    """What the uploader took out of a file: ``{"sha256": of the run's own file, "fields": {name: position}}``."""
    if not isinstance(per_run, dict) or set(per_run) != {"sha256", "fields"}:
        errors.add(f"{where} must be an object {{sha256, fields}}")
        return
    if not is_sha256(per_run["sha256"]):
        errors.add(f"{where}.sha256 must be 64 lowercase hex characters")
    fields = per_run["fields"]
    if not isinstance(fields, dict) or not fields:
        errors.add(f"{where}.fields must be a non-empty object {{field name: position in per_run_values}}")
        return
    for name, position in fields.items():
        if not name or len(name) > MAX_TEXT or not _printable(name):
            errors.add(f"{where}.fields has a name that is empty, too long or not printable")
        elif not _is_int(position) or not 0 <= position < value_count:
            errors.add(f"{where}.fields.{name[:200]} must be a position in per_run_values ({value_count} values)")


def _check_file(entry, where, source_driver, errors, sizes, value_count=0):
    if not isinstance(entry, dict):
        errors.add(f"{where} must be an object")
        return None
    missing = [key for key in FILE_REQUIRED if key not in entry]
    if missing:
        errors.add(f"{where} is missing {', '.join(missing)}")
        return None
    path = entry["path"]
    if not valid_path(path):
        errors.add(f"{where}.path must be a normalized workspace-relative path (no '..', no leading '/', "
                   f"no '\\', no control characters, <= {MAX_PATH_BYTES} bytes)")
    sha = entry["sha256"]
    if not is_sha256(sha):
        errors.add(f"{where}.sha256 must be 64 lowercase hex characters")
    size = entry["size"]
    if not _is_int(size) or size < 0 or size > 2**63 - 1:
        errors.add(f"{where}.size must be an integer >= 0")
    elif is_sha256(sha):
        if sizes.setdefault(sha, size) != size:
            errors.add(f"{where}: sha256 {sha} appears with two different sizes")
    role = entry["role"]
    if role not in ROLES:
        errors.add(f"{where}.role must be one of {', '.join(ROLES)}")
    stored = entry["stored"]
    if stored not in STORED:
        errors.add(f"{where}.stored must be one of {', '.join(STORED)}")
    verified = entry["verified"]
    if verified not in VERIFIED:
        errors.add(f"{where}.verified must be one of {', '.join(VERIFIED)}")
    media_type = entry.get("media_type")
    if media_type is not None and (not isinstance(media_type, str) or not MEDIA_TYPE_RE.fullmatch(media_type)):
        errors.add(f"{where}.media_type must be null or a media type such as text/csv")
    public = entry.get("public")
    if public not in (True, False, None):
        errors.add(f"{where}.public must be true, false or null")

    storage = entry.get("storage", {})
    if storage is None:
        storage = {}
    _check_flat_object(storage, f"{where}.storage", errors)
    # effective driver of this pointer: the location's own storage.driver (a file reused through
    # the hub may live on another driver than this upload's source) else this upload's driver
    driver = storage.get("driver") if isinstance(storage, dict) and storage.get("driver") else source_driver
    if driver is not None and driver not in DRIVERS:
        errors.add(f"{where}.storage.driver must be one of {', '.join(DRIVERS)}")

    problem = _url_problem(entry["uri"], schemes=URI_SCHEMES, what=f"{where}.uri",
                           file_allowed=(driver == "local"))
    if problem:
        errors.add(problem)
    access_url = entry.get("access_url")
    if access_url is not None:
        problem = _url_problem(access_url, schemes=("https", "http"), what=f"{where}.access_url",
                               signed_check=True)
        if problem:
            errors.add(problem)

    contains = entry.get("contains", [])
    if contains is None:
        contains = []
    if not isinstance(contains, list):
        errors.add(f"{where}.contains must be a list")
    elif contains and role != "archive":
        errors.add(f"{where}.contains is only allowed for role archive")
    elif len(contains) > MAX_CONTAINS:
        errors.add(f"{where}.contains has more than {MAX_CONTAINS} members")
    else:
        for j, member in enumerate(contains):
            mwhere = f"{where}.contains[{j}]"
            if not isinstance(member, dict):
                errors.add(f"{mwhere} must be an object")
                continue
            if not valid_path(member.get("path")):
                errors.add(f"{mwhere}.path is not a valid workspace-relative path")
            if not is_sha256(member.get("sha256")):
                errors.add(f"{mwhere}.sha256 must be 64 lowercase hex characters")
            msize = member.get("size")
            if not _is_int(msize) or msize < 0:
                errors.add(f"{mwhere}.size must be an integer >= 0")
            if member.get("per_run") is not None:
                _check_per_run(member["per_run"], f"{mwhere}.per_run", errors, value_count)

    if entry.get("per_run") is not None:
        if role != "derived":
            errors.add(f"{where}.per_run is only allowed for role derived")
        _check_per_run(entry["per_run"], f"{where}.per_run", errors, value_count)

    reused_from = entry.get("reused_from")
    if stored != "reused":
        if reused_from is not None:
            errors.add(f"{where}.reused_from is only allowed when stored is reused")
    elif reused_from is not None:
        if not isinstance(reused_from, dict):
            errors.add(f"{where}.reused_from must be an object")
        else:
            unknown = set(reused_from) - {"via", "upload_id", "run_key"}
            if unknown:
                errors.add(f"{where}.reused_from has unknown keys {sorted(unknown)}")
            if reused_from.get("via") not in REUSED_VIA:
                errors.add(f"{where}.reused_from.via must be one of {', '.join(REUSED_VIA)}")
            for key in ("upload_id", "run_key"):
                value = reused_from.get(key)
                if value is not None and not is_id(value):
                    errors.add(f"{where}.reused_from.{key} must be null or a valid id")
            if reused_from.get("via") == "hub" and verified != "none":
                errors.add(f"{where}.verified must be none for a file reused via the hub (§4)")
    return driver


def validate_record(record) -> list:
    """Every contract problem of an upload record (§2 + §4), as a list of messages; [] = valid.

    Record-level messages name the field (``"run_key must ..."``); file-entry messages start with
    the entry's index (``"files[3].path ..."``, ``"files[3].contains[0].sha256 ..."``), so a client
    can drop exactly the invalid entries. Pure function: standard library only, no I/O, never
    raises for any JSON value. Exported for the uploader's parity tests."""
    errors = _Errors()
    if not isinstance(record, dict):
        return ["the body must be a JSON object (an upload record)"]
    schema = record.get("schema")
    if schema != RECORD_SCHEMA:
        if schema == RUN_VIEW_SCHEMA:
            return [f"this is a run view ({RUN_VIEW_SCHEMA}); POST the upload record ({RECORD_SCHEMA}) instead"]
        return [f"schema must be exactly {RECORD_SCHEMA}"]
    for key in ("workflow_id", "run_key", "upload_id"):
        if not is_id(record.get(key)):
            errors.add(f"{key} must be a string of 1-200 characters [A-Za-z0-9._:@+=-] starting "
                       "with a letter or digit")
    for key in ("run_id", "activity_id"):
        value = record.get(key)
        if value is not None and not is_id(value):
            errors.add(f"{key} must be null or a valid id")
    if record.get("run_id") is not None and record.get("run_key") != record.get("run_id"):
        errors.add("run_key must equal run_id when run_id is not null (§2)")
    _opt_text(record, "activity_name", errors)
    if parse_timestamp(record.get("created_at")) is None:
        errors.add("created_at must be an ISO 8601 timestamp with a time zone (e.g. 2026-12-19T10:15:02Z)")

    driver = _check_source(record.get("source"), errors)

    manifest = record.get("manifest")
    if not isinstance(manifest, dict):
        errors.add("manifest must be an object {uri, sha256, size}")
    else:
        problem = _url_problem(manifest.get("uri"), schemes=URI_SCHEMES, what="manifest.uri",
                               file_allowed=(driver == "local"))
        if problem:
            errors.add(problem)
        if not is_sha256(manifest.get("sha256")):
            errors.add("manifest.sha256 must be 64 lowercase hex characters")
        msize = manifest.get("size")
        if msize is not None and (not _is_int(msize) or msize < 0):
            errors.add("manifest.size must be an integer >= 0")

    values = record.get("per_run_values")
    if values is None:
        values = []
    if not isinstance(values, list) or not all(
            isinstance(v, str) and v and len(v) <= MAX_TEXT and _printable(v) for v in values):
        errors.add(f"per_run_values must be a list of non-empty printable strings (<= {MAX_TEXT} chars)")
    value_count = len(values) if isinstance(values, list) else 0

    files = record.get("files")
    if not isinstance(files, list):
        errors.add("files must be a list")
    elif len(files) > MAX_FILES:
        errors.add(f"files has {len(files)} entries (limit {MAX_FILES})")
    else:
        sizes = {}
        paths = set()
        for i, entry in enumerate(files):
            _check_file(entry, f"files[{i}]", driver, errors, sizes, value_count)
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                if entry["path"] in paths:
                    errors.add(f"files[{i}].path {entry['path']!r} appears twice in this record")
                paths.add(entry["path"])
    return errors.items


def check_record(record):
    """Raise :class:`ValidationError` (first ``MAX_ERRORS`` messages) unless the record is valid;
    returns the record. Used by the server."""
    problems = validate_record(record)
    if problems:
        shown = problems[:MAX_ERRORS]
        if len(problems) > MAX_ERRORS:
            shown[-1] += f" ({len(problems) - MAX_ERRORS} more errors not shown)"
        raise ValidationError(shown)
    return record


def validate_lookup(body):
    """``{"sha256": [hex, ...]}`` with 1..1000 valid hashes -> list of unique hashes in order."""
    if not isinstance(body, dict) or not isinstance(body.get("sha256"), list):
        raise ValidationError('the body must be {"sha256": ["<64 lowercase hex>", ...]}')
    hashes = body["sha256"]
    if not 1 <= len(hashes) <= MAX_LOOKUP:
        raise ValidationError(f"sha256 must hold 1..{MAX_LOOKUP} hashes (got {len(hashes)})")
    bad = [i for i, value in enumerate(hashes) if not is_sha256(value)]
    if bad:
        raise ValidationError([f"sha256[{i}] is not 64 lowercase hex characters" for i in bad])
    return list(dict.fromkeys(hashes))


# --------------------------------------------------------------------------- uploader side (not in the hub's copy)
def filter_record(record):
    """Return ``(postable, dropped, problems)``: ``postable`` is ``record`` without the file
    entries the hub would reject; ``dropped`` lists ``(path, [errors])`` for them; ``problems``
    lists record-level errors (non-empty: the hub would refuse the whole record)."""
    files = record.get("files") if isinstance(record, dict) else None
    driver = None
    if isinstance(record, dict) and isinstance(record.get("source"), dict):
        driver = record["source"].get("driver") if record["source"].get("driver") in DRIVERS else None
    values = record.get("per_run_values") if isinstance(record, dict) else None
    value_count = len(values) if isinstance(values, list) else 0
    kept, dropped, sizes, paths = [], [], {}, set()
    for i, entry in enumerate(files if isinstance(files, list) else []):
        errors = _Errors()
        trial_sizes = dict(sizes)
        _check_file(entry, f"files[{i}]", driver, errors, trial_sizes, value_count)
        path = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(path, str) and path in paths:
            errors.add(f"files[{i}].path {path!r} appears twice in this record")
        if errors.items:
            dropped.append((path, errors.items))
            continue
        sizes.update(trial_sizes)
        paths.add(path)
        kept.append(entry)
    postable = dict(record, files=kept) if isinstance(record, dict) else record
    try:
        problems = list(validate_record(postable) or [])
    except ValidationError as error:  # older hub versions raised instead of returning the list
        problems = error.errors
    return postable, dropped, problems
