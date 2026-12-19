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
import unicodedata
import urllib.parse
from typing import Optional

_ESCAPED_CATEGORIES = ("Cc", "Cf", "Zl", "Zp", "Zs")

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

    def location(self, key: str, remote: Optional[dict]) -> dict:
        """Durable pointer to a stored object, for upload records (``akoflow.metadata-uploads/v1`` file entries):
        ``{"uri", "access_url", "public", "storage"}``. ``remote`` is the object's manifest
        ``remote`` record (version ids, backend-specific ``extra``). Never contains secrets."""
        return {"uri": self.uri(key), "access_url": None, "public": None,
                "storage": {"driver": self.name, "key": key}}

    def source(self, prefix: str, layout: str) -> dict:
        """``source`` of an upload record: this upload's destination, never secrets."""
        return {"driver": self.name, "prefix": prefix, "layout": layout}

    def finalize(self, complete: bool) -> dict:
        """Called after every file was processed (e.g. publish a Dataverse dataset)."""
        return {}

    def key_for(self, prefix: str, relpath: str) -> str:
        return f"{prefix}/{relpath}" if prefix else relpath


def escape_uri_path(text: str) -> str:
    """Percent-encode only what would break URI parsing or validation (``%``, ``?``, ``#``, any
    whitespace – including NBSP and other Unicode spaces – and control/format characters);
    everything else (including non-ASCII) is kept as stored, so
    ``s3://bucket/<key>`` stays readable and matches the object key."""
    out = []
    for char in text:
        if char in "%?#" or char.isspace() or unicodedata.category(char) in _ESCAPED_CATEGORIES:
            out.append("".join(f"%{b:02X}" for b in char.encode("utf-8")))
        else:
            out.append(char)
    return "".join(out)


def quote_url_path(text: str) -> str:
    """Full percent-encoding of an object key for an http(s) URL path."""
    return urllib.parse.quote(text, safe="/")


def clean_base_url(url: Optional[str]) -> Optional[str]:
    """scheme://host[:port][/path] with no userinfo, query or fragment (never leak credentials)."""
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return None
    host = parts.hostname
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), "", ""))


def remote_version(remote: Optional[dict]) -> Optional[str]:
    """Version id / generation recorded for an object (upload response, else read-back)."""
    if not remote:
        return None
    version = remote.get("version") or (remote.get("read_back") or {}).get("version")
    return None if version in (None, "", "null") else str(version)
