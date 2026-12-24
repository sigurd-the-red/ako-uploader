"""A directory used as a storage backend (shared filesystems, NFS, tests, emulation).

Writes go to a temporary ``.part`` file that is fsync'ed and then linked into place:
``os.link`` fails if the target exists, which gives an atomic create-only write.
``stat`` re-reads the stored bytes and computes SHA-256, so verification is end-to-end.
"""
from __future__ import annotations

import os
import shutil
import uuid
from typing import Optional

from ..errors import BackendError, ConflictError, PermissionDenied, UsageError
from ..integrity import hash_file
from .base import Backend, Capabilities, PutRequest, RemoteObject, escape_uri_path


class LocalBackend(Backend):
    name = "local"
    capabilities = Capabilities(create_only=True, checksums=("sha256",), multipart=False, resumable=False,
                                versioning_ids=False, server_side_encryption=False,
                                empty_directories=True, overwrite=True)

    def __init__(self, path: str):
        if not path:
            raise UsageError("destination.path is required for the local driver")
        self.root = os.path.abspath(path)

    def describe(self) -> dict:
        return {"driver": self.name, "path": self.root}

    def prepare(self) -> None:
        try:
            os.makedirs(self.root, exist_ok=True)
        except OSError as exc:
            raise BackendError(f"cannot create destination directory {self.root}: {exc}") from exc

    def _path(self, key: str) -> str:
        target = os.path.realpath(os.path.join(self.root, *key.split("/")))
        if not target.startswith(os.path.realpath(self.root) + os.sep):
            raise BackendError(f"object key escapes the destination: {key}")
        return target

    def uri(self, key: str) -> str:
        return "file://" + escape_uri_path(self._path(key) if key else self.root)

    def source(self, prefix: str, layout: str) -> dict:
        return {"driver": self.name, "root": self.root, "prefix": prefix, "layout": layout}

    def location(self, key: str, remote: Optional[dict]) -> dict:
        return {"uri": self.uri(key), "access_url": None, "public": False,
                "storage": {"driver": self.name, "root": self.root, "key": key}}

    def stat(self, key: str) -> Optional[RemoteObject]:
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        digests = hash_file(path, ())
        return RemoteObject(key=key, size=digests.size, checksums={"sha256": digests.sha256},
                            uri=self.uri(key), source="read-back")

    def put(self, request: PutRequest) -> RemoteObject:
        target = self._path(request.key)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        partial = target + f".part-{os.getpid()}-{uuid.uuid4().hex[:12]}"
        try:
            with open(request.local.path, "rb") as src, open(partial, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if request.overwrite:
                os.replace(partial, target)
            else:
                try:
                    os.link(partial, target)
                except FileExistsError:
                    raise ConflictError("object already exists") from None
                finally:
                    if os.path.exists(partial):
                        os.unlink(partial)
        except PermissionError as exc:
            raise PermissionDenied(str(exc)) from exc
        except OSError as exc:
            if isinstance(exc, FileExistsError):
                raise ConflictError("object already exists") from exc
            raise BackendError(f"write failed: {exc}") from exc
        finally:
            if os.path.exists(partial):
                os.unlink(partial)
        stored = self.stat(request.key)
        if stored is None:
            raise BackendError("object missing right after the write")
        stored.source = "read-back"
        return stored
