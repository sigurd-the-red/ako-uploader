"""Google Cloud Storage (and fake-gcs-server) through google-cloud-storage.

Ported from akoflow-driver-gcs-uploader 0.2.0 (credential resolution, create-only writes
with ``if_generation_match=0``, error translation, checksum comparison) so behaviour and
environment variables stay compatible.

Integrity
    ``upload_from_filename(..., checksum="md5")`` makes the client validate the hash
    returned by the server; we then compare the MD5 (or CRC32C, for composite objects
    without MD5) reported in the response ourselves and record it.
Resumable
    Files larger than one chunk use the JSON API resumable protocol inside the process,
    with the library's retries (enabled because the request has a generation
    precondition). Resuming in a *later process* would need the session URI to be kept;
    that is not implemented: an interrupted file is uploaded again on the next run.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.parse
from pathlib import Path
from typing import Optional

from ..errors import (BackendError, ChecksumMismatch, ConflictError, PermissionDenied, TransientError,
                      UsageError)
from .base import (Backend, Capabilities, PutRequest, RemoteObject, clean_base_url, escape_uri_path, quote_url_path,
                   remote_version)

BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
MAX_OBJECT_NAME_BYTES = 1024


class GoogleExceptions:
    """Namespace with the exception classes the backend needs (injectable for tests)."""

    def __init__(self, **classes):
        self.__dict__.update(classes)


def load_google_exceptions() -> GoogleExceptions:
    try:
        from google.api_core import exceptions as gexc  # type: ignore
        import requests  # type: ignore
    except ImportError as exc:
        raise UsageError("the gcs driver needs google-cloud-storage (pip install google-cloud-storage)") from exc

    try:  # google-cloud-storage 3.x
        from google.cloud.storage.exceptions import DataCorruption  # type: ignore
    except ImportError:
        try:  # 2.x
            from google.resumable_media.common import DataCorruption  # type: ignore
        except ImportError:  # pragma: no cover - depends on library version
            DataCorruption = type("DataCorruption", (Exception,), {})
    transient = (gexc.TooManyRequests, gexc.InternalServerError, gexc.BadGateway, gexc.ServiceUnavailable,
                 gexc.GatewayTimeout, requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                 requests.exceptions.ChunkedEncodingError, ConnectionError, TimeoutError)
    return GoogleExceptions(PreconditionFailed=gexc.PreconditionFailed, Forbidden=gexc.Forbidden,
                            NotFound=gexc.NotFound, Conflict=gexc.Conflict, DataCorruption=DataCorruption,
                            transient=transient)


def resolve_credentials(env: dict) -> tuple:
    """(path, info, label, paths_to_exclude) – same variables as the GCS uploader."""
    path = env.get("GCS_CREDENTIALS_FILE")
    raw, b64 = env.get("GCS_CREDENTIALS_JSON"), env.get("GCS_CREDENTIALS_B64")
    adc_path = env.get("GOOGLE_APPLICATION_CREDENTIALS")
    exclude = [p for p in (path, adc_path) if p]
    if path:
        try:
            info = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read the credentials file {path}: {exc}") from exc
        if info.get("type") != "service_account":
            raise UsageError("GCS_CREDENTIALS_FILE must be a service-account key")
        return path, None, "service-account-file", exclude
    if raw or b64:
        try:
            text = raw if raw else base64.b64decode(b64 or "", validate=True).decode("utf-8")
            info = json.loads(text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise UsageError("GCS_CREDENTIALS_JSON / GCS_CREDENTIALS_B64 is not a valid service-account "
                             "JSON key (plain or base64)") from exc
        if not isinstance(info, dict) or info.get("type") != "service_account":
            raise UsageError("GCS_CREDENTIALS_JSON / GCS_CREDENTIALS_B64 must be a service-account key")
        return None, info, "service-account-env", exclude
    return None, None, "application-default-credentials", exclude


class GCSBackend(Backend):
    name = "gcs"
    capabilities = Capabilities(create_only=True, checksums=("md5", "crc32c"), multipart=False, resumable=False,
                                versioning_ids=True, server_side_encryption=True, empty_directories=False,
                                overwrite=True)

    def __init__(self, bucket: str, *, client=None, exceptions: Optional[GoogleExceptions] = None,
                 project: Optional[str] = None, chunk_size: int = 16 * 1024 * 1024,
                 kms_key_name: Optional[str] = None, create_bucket: bool = False,
                 emulator_host: Optional[str] = None, env: Optional[dict] = None, timeout: int = 300, log=None):
        if not bucket:
            raise UsageError("destination.bucket is required for the gcs driver")
        if not BUCKET_RE.match(bucket):
            raise UsageError(f"'{bucket}' is not a valid GCS bucket name")
        self.bucket_name = bucket
        self.project = project
        self.chunk_size = max(256 * 1024, (chunk_size // (256 * 1024)) * 256 * 1024)  # multiple of 256 KiB
        self.kms_key_name = kms_key_name
        self.create_bucket = create_bucket
        self.emulator_host = emulator_host
        self.timeout = timeout
        self._client = client
        self._exc = exceptions
        self._env = env or {}
        self._log = log or (lambda message: None)
        self.bucket = None
        _, _, self.credentials_label, self.sensitive_paths = (
            (None, None, "none (emulator)", []) if emulator_host else resolve_credentials(self._env))

    @property
    def exc(self) -> GoogleExceptions:
        if self._exc is None:
            self._exc = load_google_exceptions()
        return self._exc

    @property
    def client(self):
        if self._client is None:
            try:
                from google.cloud import storage  # type: ignore
                from google.auth.exceptions import DefaultCredentialsError  # type: ignore
            except ImportError as exc:
                raise UsageError("the gcs driver needs google-cloud-storage (pip install google-cloud-storage)") from exc
            path, info, _, _ = resolve_credentials(self._env)
            try:
                if self.emulator_host:
                    from google.auth.credentials import AnonymousCredentials  # type: ignore

                    self._client = storage.Client(project=self.project or "local-project",
                                                  credentials=AnonymousCredentials(),
                                                  client_options={"api_endpoint": self.emulator_host})
                elif info is not None:
                    self._client = storage.Client.from_service_account_info(info, project=self.project)
                elif path:
                    self._client = storage.Client.from_service_account_json(path, project=self.project)
                else:
                    self._client = storage.Client(project=self.project)
            except DefaultCredentialsError as exc:
                raise UsageError("no Google credentials found: set GCS_CREDENTIALS_FILE, GCS_CREDENTIALS_B64, "
                                 "GCS_CREDENTIALS_JSON or configure Application Default Credentials") from exc
        return self._client

    def describe(self) -> dict:
        return {"driver": self.name, "bucket": self.bucket_name, "project": self.project,
                "emulator_host": self.emulator_host, "credentials": self.credentials_label,
                "kms_key_name": self.kms_key_name, "chunk_size_bytes": self.chunk_size}

    def uri(self, key: str) -> str:
        return f"gs://{self.bucket_name}/{escape_uri_path(key)}"

    def source(self, prefix: str, layout: str) -> dict:
        return {"driver": self.name, "bucket": self.bucket_name, "endpoint": clean_base_url(self.emulator_host),
                "prefix": prefix, "layout": layout}

    def location(self, key: str, remote: Optional[dict]) -> dict:
        generation = remote_version(remote)
        uri = self.uri(key) + (f"?generation={urllib.parse.quote(generation, safe='')}" if generation else "")
        host = clean_base_url(self.emulator_host) or "https://storage.googleapis.com"
        return {"uri": uri, "access_url": f"{host}/{self.bucket_name}/{quote_url_path(key)}", "public": None,
                "storage": {"driver": self.name, "bucket": self.bucket_name, "key": key,
                            "generation": generation}}

    def key_for(self, prefix: str, relpath: str) -> str:
        key = super().key_for(prefix, relpath)
        if "\n" in key or "\r" in key or len(key.encode("utf-8")) > MAX_OBJECT_NAME_BYTES:
            raise UsageError(f"invalid GCS object name (line break or > {MAX_OBJECT_NAME_BYTES} bytes): {key!r}")
        return key

    def _translate(self, error: Exception) -> Exception:
        exc = self.exc
        if isinstance(error, exc.PreconditionFailed):
            return ConflictError("object already exists")
        if isinstance(error, exc.Forbidden):
            return PermissionDenied(str(error))
        if isinstance(error, exc.DataCorruption):
            return ChecksumMismatch(f"client-side hash check failed: {error}")
        if isinstance(error, exc.transient):
            return TransientError(f"{type(error).__name__}: {error}")
        return BackendError(f"{type(error).__name__}: {error}")

    def prepare(self) -> None:
        exc = self.exc
        try:
            bucket = self.client.lookup_bucket(self.bucket_name)
        except exc.Forbidden:
            self._log("WARNING: no permission to read bucket metadata; assuming the bucket exists")
            self.bucket = self.client.bucket(self.bucket_name)
            return
        if bucket is None:
            if not (self.create_bucket or self.emulator_host):
                raise UsageError(f"bucket '{self.bucket_name}' was not found (create it first, or set "
                                 "destination.create_bucket: true)")
            try:
                bucket = self.client.create_bucket(self.bucket_name, project=self.project)
            except exc.Conflict:
                bucket = self.client.bucket(self.bucket_name)
        self.bucket = bucket

    def _remote(self, blob, key: str, source: str) -> RemoteObject:
        checksums = {}
        if getattr(blob, "md5_hash", None):
            checksums["md5"] = blob.md5_hash
        if getattr(blob, "crc32c", None):
            checksums["crc32c"] = blob.crc32c
        size = None if blob.size is None else int(blob.size)
        generation = None if blob.generation is None else str(blob.generation)
        return RemoteObject(key=key, size=size, checksums=checksums, version=generation, uri=self.uri(key),
                            source=source, extra={"declared_sha256": (getattr(blob, "metadata", None) or {})
                                                  .get("akoflow-sha256")})

    def stat(self, key: str) -> Optional[RemoteObject]:
        if self.bucket is None:
            self.bucket = self.client.bucket(self.bucket_name)
        try:
            blob = self.bucket.get_blob(key)
        except Exception as error:  # noqa: BLE001
            if isinstance(error, self.exc.NotFound):
                return None
            raise self._translate(error) from error
        if blob is None:
            return None
        return self._remote(blob, key, "stat")

    def put(self, request: PutRequest) -> RemoteObject:
        if self.bucket is None:
            self.bucket = self.client.bucket(self.bucket_name)
        kwargs = {"chunk_size": self.chunk_size}
        if self.kms_key_name:
            kwargs["kms_key_name"] = self.kms_key_name
        blob = self.bucket.blob(request.key, **kwargs)
        blob.metadata = {"akoflow-sha256": request.local.sha256}
        upload_kwargs = {"checksum": "md5", "timeout": self.timeout}
        if request.content_type:
            upload_kwargs["content_type"] = request.content_type
        if not request.overwrite:
            upload_kwargs["if_generation_match"] = 0  # create-only
        try:
            blob.upload_from_filename(request.local.path, **upload_kwargs)
        except Exception as error:  # noqa: BLE001
            raise self._translate(error) from error
        # the library fills the blob from the server's response: no extra read permission needed
        return self._remote(blob, request.key, "upload-response")
