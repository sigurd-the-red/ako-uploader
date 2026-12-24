"""Backend-independent transfer policy: existing objects, deduplication, retries,
change detection and verification. Backends only provide stat/put."""
from __future__ import annotations

import dataclasses
import os
from typing import Callable, Optional

from .errors import (BackendError, ChecksumMismatch, ConflictError, PermissionDenied, TransientError,
                     UsageError)
from .integrity import LocalDigests, Verification, verify_remote
from .retry import with_retries
from .selection import FileIdentity

# object statuses
PLANNED = "planned"
UPLOADED = "uploaded"
REUSED = "reused"                    # content-addressed object already stored and verified
DEDUPLICATED = "deduplicated"        # backend already holds identical content under another name
SKIPPED_IDENTICAL = "skipped_identical"
REUSED_RELEASED = "reused_released"  # not uploaded: identical file of a released Dataverse dataset is referenced
REUSED_HUB = "reused_hub"            # not uploaded: AkôHub already knew the SHA-256 (pointer to its location)
SKIPPED_EXISTING = "skipped_existing"
CONFLICT = "conflict"
FAILED = "failed"
SUCCESS = {UPLOADED, REUSED, DEDUPLICATED, SKIPPED_IDENTICAL, REUSED_RELEASED, REUSED_HUB}
EXTERNAL_STATUSES = {REUSED_RELEASED, REUSED_HUB}  # stored outside this upload's keys
EXTERNAL_SOURCES = ("released-file",)  # RemoteObject.source: the object lives outside the destination
FAILURES = {CONFLICT, FAILED}


@dataclasses.dataclass
class Item:
    """One object to store at the destination."""

    relpath: str                     # path in the published tree (relative to the prefix)
    path: str                        # local file holding the bytes
    # original | blanked | derived | sidecar | values | archive | compressed | bag-tag | ro-crate | manifest
    role: str
    digests: LocalDigests
    identity: FileIdentity
    format: str
    content_type: Optional[str]
    key: str = ""
    uri: str = ""
    status: str = PLANNED
    verification: Optional[Verification] = None
    remote: Optional[dict] = None
    attempts: int = 0
    error: Optional[str] = None
    warnings: list = dataclasses.field(default_factory=list)
    derived_from: Optional[dict] = None
    members: Optional[list] = None
    per_run: Optional[dict] = None       # {"sha256": of this run's own file, "values": {field: characters taken out}}
    content_addressed: bool = False
    reused_from: Optional[dict] = None   # {"via": "hub"|"dataverse-search", "upload_id", "run_key"}
    hub_location: Optional[dict] = None  # the AkôHub location this item points to (hub reuse)

    def as_manifest(self) -> dict:
        record = {
            "path": self.relpath, "role": self.role, "key": self.key, "uri": self.uri, "size": self.digests.size,
            "sha256": self.digests.sha256, "format": self.format, "content_type": self.content_type,
            "status": self.status,
            "verification": self.verification.as_dict() if self.verification else {"status": "not-performed"},
        }
        for name in ("remote", "error", "derived_from", "per_run", "members", "reused_from"):
            value = getattr(self, name)
            if value:
                record[name] = value
        if self.attempts:
            record["attempts"] = self.attempts
        if self.warnings:
            record["warnings"] = self.warnings
        if self.content_addressed:
            record["content_addressed"] = True
        if self.hub_location is not None or self.status in (REUSED_RELEASED, REUSED_HUB):
            # not stored under this upload's prefix: the object is the pointer `uri`
            record["key"], record["external"] = None, True
        return record


@dataclasses.dataclass
class Policy:
    if_exists: str = "fail"
    verify_after_upload: bool = True
    require_checksum: bool = False
    retries: int = 5
    state_dir: Optional[str] = None
    # objects at least this large are looked up before sending, so a rerun does not
    # re-transfer them only to find identical content (the create-only write stays as the race guard)
    stat_first_min_bytes: Optional[int] = None


def _remote_record(remote) -> dict:
    record = {"checksums": remote.checksums, "source": remote.source}
    if remote.version:
        record["version"] = remote.version
    if remote.size is not None:
        record["size"] = remote.size
    extra = {k: v for k, v in (remote.extra or {}).items() if v is not None}
    if extra:
        record["extra"] = extra
    return record


def _verify(item: Item, remote, require_checksum: bool) -> Verification:
    return verify_remote(item.digests, remote.size, remote.checksums, composite_part_size=remote.composite_part_size,
                         source=remote.source, allow_size_only=not require_checksum)


def _state_path(policy: Policy, item: Item) -> Optional[str]:
    if not policy.state_dir:
        return None
    import hashlib

    token = hashlib.sha256(item.key.encode("utf-8")).hexdigest()[:24]
    return os.path.join(policy.state_dir, f"multipart-{token}.json")


def transfer_item(item: Item, backend, policy: Policy, log: Callable[[str], None]) -> Item:
    from .backends.base import PutRequest

    def note_retry(attempt: int, error: Exception, wait: float) -> None:
        item.attempts = attempt + 1
        log(f"  retry {attempt}/{policy.retries - 1} for {item.relpath} in {wait:.1f}s ({error})")

    def stat():
        return with_retries(lambda: backend.stat(item.key), policy.retries, f"stat {item.relpath}", note_retry)

    def classify_existing(existing) -> Optional[str]:
        verification = _verify(item, existing, require_checksum=True)
        if verification.status == "verified":
            item.verification = verification
            item.remote = _remote_record(existing)
            return SKIPPED_IDENTICAL
        return None

    try:
        if FileIdentity.of(item.path) != item.identity:
            raise_changed(item, "changed after it was hashed")
        # ---------------------------------------------------------------- existing object?
        if item.content_addressed:
            existing = stat()
            if existing is not None:
                # reusing content by name alone requires a real checksum match, never size only
                verification = _verify(item, existing, require_checksum=True)
                if verification.status == "verified":
                    item.status, item.verification, item.remote = REUSED, verification, _remote_record(existing)
                    return item
                item.status, item.verification = FAILED, verification
                item.error = ("content-addressed object exists but does not match its SHA-256 name; "
                              "the stored copy may be corrupted" if verification.status == "mismatch" else
                              "content-addressed object exists but cannot be verified by checksum "
                              f"({verification.detail}); not reused")
                return item
        overwrite = False
        must_stat_first = (policy.if_exists in ("skip", "overwrite") or not backend.capabilities.create_only
                           or (policy.stat_first_min_bytes is not None
                               and item.digests.size >= policy.stat_first_min_bytes))
        if must_stat_first and not item.content_addressed:
            try:
                existing = stat()
            except PermissionDenied:
                if not backend.capabilities.create_only or policy.if_exists != "fail":
                    raise
                # write-only credentials: skip the lookup, the create-only write still protects
                existing = None
                item.warnings.append("no permission to look up the destination first; relying on the "
                                     "create-only write")
            if existing is not None:
                if classify_existing(existing):
                    item.status = SKIPPED_IDENTICAL
                    return item
                if policy.if_exists == "skip":
                    item.status, item.remote = SKIPPED_EXISTING, _remote_record(existing)
                    item.error = "destination object exists with different content; left untouched"
                    return item
                if policy.if_exists == "fail":
                    item.status, item.remote = CONFLICT, _remote_record(existing)
                    item.error = "destination object exists with different content (if_exists: fail)"
                    return item
                overwrite = True
        # ---------------------------------------------------------------- upload
        request = PutRequest(local=item.digests, key=item.key, content_type=item.content_type, overwrite=overwrite,
                             state_path=_state_path(policy, item))
        item.attempts = max(item.attempts, 1)
        try:
            remote = with_retries(lambda: backend.put(request), policy.retries, f"upload {item.relpath}", note_retry)
        except ConflictError as error:
            existing = None
            try:
                existing = stat()
            except PermissionDenied:
                item.warnings.append("no permission to read the existing object; cannot compare it")
            if existing is not None and classify_existing(existing):
                item.status = SKIPPED_IDENTICAL
                return item
            item.status = SKIPPED_EXISTING if policy.if_exists == "skip" else CONFLICT
            item.error = f"destination object exists ({error})" + (
                "" if policy.if_exists == "skip" else "; different content or could not compare")
            if existing is not None:
                item.remote = _remote_record(existing)
            return item
        if FileIdentity.of(item.path) != item.identity:
            raise_changed(item, "was modified while it was being uploaded")
        # ---------------------------------------------------------------- verification
        item.remote = _remote_record(remote)
        verification = _verify(item, remote, policy.require_checksum)
        if policy.verify_after_upload and remote.source not in ("read-back",) + EXTERNAL_SOURCES:
            readable = True
            stored_key = remote.key or item.key  # deduplicated content lives under another name
            try:
                again = with_retries(lambda: backend.stat(stored_key), policy.retries, f"stat {item.relpath}",
                                     note_retry)
            except PermissionDenied:
                again, readable = None, False
                item.warnings.append("no permission to read the object back; verified from the upload response")
            if again is None and readable:
                verification = Verification("unverified", detail="object not found when read back after upload",
                                            source="read-back")
            elif again is not None:
                second = _verify(item, again, policy.require_checksum)
                item.remote["read_back"] = _remote_record(again)
                # an independent read-back is the better evidence, but any mismatch wins
                if verification.status != "mismatch" and (
                        second.status in ("mismatch", "verified") or verification.status != "verified"):
                    verification = second
        item.verification = verification
        if verification.status == "mismatch":
            item.status, item.error = FAILED, f"verification failed: {verification.detail}"
        elif not verification.ok:
            item.status, item.error = FAILED, f"not verified: {verification.detail}"
        elif remote.source in EXTERNAL_SOURCES:
            item.status = REUSED_RELEASED
            item.reused_from = {"via": "dataverse-search", "upload_id": None, "run_key": None}
            item.warnings.append("not uploaded: identical released file referenced "
                                 f"({(remote.extra or {}).get('file_pid') or remote.uri})")
        elif remote.source == "existing-duplicate":
            item.status = DEDUPLICATED
            item.warnings.append(f"identical content already stored as '{(remote.extra or {}).get('duplicate_of')}'")
        else:
            item.status = UPLOADED
        if verification.status == "size-only":
            item.warnings.append("the backend reported no checksum: verified by size only")
        return item
    except _Changed:
        return item
    except ChecksumMismatch as error:
        item.status, item.error = FAILED, f"checksum rejected by the backend: {error}"
    except TransientError as error:
        item.status, item.error = FAILED, f"gave up after {policy.retries} attempts: {error}"
    except PermissionDenied as error:
        item.status, item.error = FAILED, f"permission denied: {error}"
    except (BackendError, UsageError, OSError) as error:
        item.status, item.error = FAILED, f"{type(error).__name__}: {error}"
    return item


class _Changed(Exception):
    pass


def raise_changed(item: Item, what: str) -> None:
    item.status = FAILED
    item.error = f"local file {what}; refusing to record a checksum that may not describe the stored bytes"
    raise _Changed()
