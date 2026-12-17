"""The narrow interface every storage backend implements.

Shared logic (selection, conversion, packaging, hashing, deduplication decisions,
``if_exists`` policy, retries, verification, manifests) lives outside the backends.
A backend only answers three questions – *what is stored under this key*, *store this
file under this key*, and (optionally) *finish the publication* – and declares what it
can do through :class:`Capabilities`, so unsupported requests fail explicitly instead of
being emulated badly.
"""
from __future__ import annotations

import abc
import dataclasses
from typing import Optional

from ..integrity import LocalDigests


@dataclasses.dataclass(frozen=True)
class Capabilities:
    create_only: bool          # atomic "create if absent" (no overwrite race)
    checksums: tuple           # checksum methods the backend can report
    multipart: bool            # large objects are sent in parts
    resumable: bool            # an interrupted transfer can continue in a later process
    versioning_ids: bool       # reports an object version/generation id
    server_side_encryption: bool
    empty_directories: bool    # can represent an empty directory
    overwrite: bool            # can replace an existing object


@dataclasses.dataclass
class RemoteObject:
    key: str
    size: Optional[int]
    checksums: dict = dataclasses.field(default_factory=dict)  # method -> value (see integrity)
    version: Optional[str] = None
    uri: Optional[str] = None
    extra: dict = dataclasses.field(default_factory=dict)
    source: str = "stat"        # upload-response | stat | head …
    composite_part_size: Optional[int] = None


@dataclasses.dataclass
class PutRequest:
    local: LocalDigests
    key: str
    content_type: Optional[str]
    overwrite: bool
    state_path: Optional[str] = None   # where resumable state may be kept


class Backend(abc.ABC):
    name: str = "abstract"
    capabilities: Capabilities

    @abc.abstractmethod
    def describe(self) -> dict:
        """Destination description for the manifest. Never include credentials."""

    def prepare(self) -> None:
        """Check that the destination is reachable/usable (called once, not in dry runs)."""

    @abc.abstractmethod
    def uri(self, key: str) -> str:
        """Human/machine readable location of ``key``."""

    @abc.abstractmethod
    def stat(self, key: str) -> Optional[RemoteObject]:
        """Return what is stored under ``key`` or None."""

    @abc.abstractmethod
    def put(self, request: PutRequest) -> RemoteObject:
        """Store the file. Must raise ConflictError when ``overwrite`` is False and the key
        exists (atomically if ``capabilities.create_only``). Must not report success unless
        the backend acknowledged the complete object."""

    def finalize(self, complete: bool) -> dict:
        """Called after every file was processed (e.g. publish a Dataverse dataset)."""
        return {}

    def key_for(self, prefix: str, relpath: str) -> str:
        return f"{prefix}/{relpath}" if prefix else relpath
