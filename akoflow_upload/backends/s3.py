"""Amazon S3 and S3-compatible services (MinIO, Ceph RGW, LocalStack, …) through boto3.

Integrity
    * single-request uploads send ``ChecksumSHA256``: S3 recomputes it and rejects the
      request on mismatch, and returns it so we can compare;
    * multipart uploads use SHA-256 per part (verified by S3 on every ``UploadPart``);
      the object checksum is then a COMPOSITE value ``base64(sha256(part digests))-N``
      which we recompute locally with the same part size;
    * ``HeadObject`` with ``ChecksumMode=ENABLED`` is used for read-back verification;
    * ETags are recorded for information only and never treated as MD5.

No overwrite
    ``If-None-Match: *`` on ``PutObject`` and ``CompleteMultipartUpload`` makes writes
    create-only and atomic. Endpoints that do not implement conditional writes can set
    ``destination.conditional_writes: false``: the driver then checks with ``HeadObject``
    first, which leaves a small race window (recorded in the manifest).

Resumable
    Multipart state (upload id, part ETags/checksums) is kept in the state directory after
    every part. A rerun of the activity resumes the same upload after confirming the parts
    with ``ListParts``. Transient failures keep the state; permanent ones abort the upload.
    Configure a bucket lifecycle rule ``AbortIncompleteMultipartUpload`` to reclaim parts of
    uploads that are never resumed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import urllib.parse
from typing import Optional

from ..errors import (BackendError, ChecksumMismatch, ConflictError, PermissionDenied, TransientError,
                      UsageError)
from ..integrity import composite_for, hex_to_b64
from ..retry import with_retries
from .base import (Backend, Capabilities, PutRequest, RemoteObject, clean_base_url, escape_uri_path, quote_url_path,
                   remote_version)

TRANSIENT_CODES = {"RequestTimeout", "RequestTimeTooSkewed", "SlowDown", "InternalError", "ServiceUnavailable",
                   "Throttling", "ThrottlingException", "RequestLimitExceeded", "OperationAborted",
                   "BadDigest", "XAmzContentSHA256Mismatch"}
NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}


def _error_info(error: Exception) -> tuple:
    response = getattr(error, "response", None) or {}
    code = str((response.get("Error") or {}).get("Code", ""))
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code, status


def translate(error: Exception) -> Exception:
    """Map botocore (or fake) errors to the uploader's error types."""
    code, status = _error_info(error)
    name = type(error).__name__
    if code in ("PreconditionFailed", "ConditionalRequestConflict") or status == 412:
        return ConflictError("object already exists")
    if code in ("AccessDenied", "Forbidden", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
        return PermissionDenied(f"{code or name}: {error}")
    if code in ("InvalidDigest",):
        return ChecksumMismatch(f"{code}: {error}")
    if code == "NotImplemented" or status == 501:
        return UsageError(f"the S3 endpoint does not implement this request ({code}); if it lacks "
                          "conditional writes set destination.conditional_writes: false")
    if code in TRANSIENT_CODES or (isinstance(status, int) and (status >= 500 or status == 429)):
        return TransientError(f"{code or name}: {error}")
    if name in ("EndpointConnectionError", "ConnectionClosedError", "ReadTimeoutError", "ConnectTimeoutError",
                "ConnectionError", "TimeoutError", "ResponseStreamingError", "IncompleteReadError",
                "ProxyConnectionError") or isinstance(error, (ConnectionError, TimeoutError)):
        return TransientError(f"{name}: {error}")
    return BackendError(f"{code or name}: {error}")


def _checksums_from(response: dict) -> dict:
    value = response.get("ChecksumSHA256")
    if not value:
        return {}
    if "-" in value:
        return {"sha256-composite": value}
    return {"sha256": value}


class S3Backend(Backend):
    name = "s3"
    capabilities = Capabilities(create_only=True, checksums=("sha256", "sha256-composite"), multipart=True,
                                resumable=True, versioning_ids=True, server_side_encryption=True,
                                empty_directories=False, overwrite=True)

    def __init__(self, bucket: str, *, client=None, endpoint_url: Optional[str] = None,
                 region: Optional[str] = None, storage_class: Optional[str] = None,
                 conditional_writes: bool = True, addressing_style: Optional[str] = None,
                 sse: str = "none", kms_key_id: Optional[str] = None,
                 multipart_threshold: int = 64 * 1024 * 1024, part_size: int = 16 * 1024 * 1024,
                 timeout: int = 300, part_retries: int = 1, log=None):
        if not bucket:
            raise UsageError("destination.bucket is required for the s3 driver")
        self.bucket = bucket
        self.endpoint_url = endpoint_url
        self.region = region
        self.storage_class = storage_class
        self.conditional_writes = conditional_writes
        self.addressing_style = addressing_style
        self.sse, self.kms_key_id = sse, kms_key_id
        self.multipart_threshold = multipart_threshold
        self.part_size = part_size
        self.timeout = timeout
        self.part_retries = part_retries
        self._client = client
        self._log = log or (lambda message: None)

    # ------------------------------------------------------------------ setup
    @property
    def client(self):
        if self._client is None:
            try:
                from boto3.session import Session  # type: ignore
                from botocore.config import Config  # type: ignore
            except ImportError as exc:
                raise UsageError("the s3 driver needs boto3 (pip install boto3)") from exc
            s3_options = {}
            if self.addressing_style or self.endpoint_url:
                s3_options["addressing_style"] = self.addressing_style or "path"
            config = Config(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=10,
                            read_timeout=self.timeout, s3=s3_options)
            self._client = Session(region_name=self.region or None).client(
                "s3", endpoint_url=self.endpoint_url or None, config=config)
        return self._client

    def describe(self) -> dict:
        return {"driver": self.name, "bucket": self.bucket, "endpoint_url": self.endpoint_url,
                "region": self.region, "storage_class": self.storage_class,
                "conditional_writes": self.conditional_writes,
                "server_side_encryption": self.sse, "kms_key_id": self.kms_key_id,
                "multipart_threshold_bytes": self.multipart_threshold, "part_size_bytes": self.part_size}

    def prepare(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except Exception as error:  # noqa: BLE001
            if isinstance(error, UsageError):  # e.g. boto3 missing: a configuration problem, exit 2
                raise
            translated = translate(error)
            code, status = _error_info(error)
            if status == 404 or code in ("NoSuchBucket", "404"):
                raise UsageError(f"bucket '{self.bucket}' does not exist") from error
            if isinstance(translated, PermissionDenied):
                self._log(f"WARNING: no permission to inspect bucket '{self.bucket}' (HeadBucket); continuing")
                return
            raise translated from error

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{escape_uri_path(key)}"

    def source(self, prefix: str, layout: str) -> dict:
        return {"driver": self.name, "bucket": self.bucket, "endpoint": clean_base_url(self.endpoint_url),
                "region": self.region, "prefix": prefix, "layout": layout}

    def location(self, key: str, remote: Optional[dict]) -> dict:
        version = remote_version(remote)
        uri = self.uri(key) + (f"?versionId={urllib.parse.quote(version, safe='')}" if version else "")
        endpoint = clean_base_url(self.endpoint_url)
        if endpoint:  # S3-compatible service: path style
            access_url = f"{endpoint}/{self.bucket}/{quote_url_path(key)}"
        else:
            host = f"{self.bucket}.s3.{self.region}.amazonaws.com" if self.region else f"{self.bucket}.s3.amazonaws.com"
            access_url = f"https://{host}/{quote_url_path(key)}"
        return {"uri": uri, "access_url": access_url, "public": None,
                "storage": {"driver": self.name, "bucket": self.bucket, "key": key, "endpoint": endpoint,
                            "region": self.region, "version": version}}

    # ------------------------------------------------------------------ operations
    def stat(self, key: str) -> Optional[RemoteObject]:
        try:
            response = self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        except Exception as error:  # noqa: BLE001
            code, status = _error_info(error)
            if status == 404 or code in NOT_FOUND_CODES:
                return None
            raise translate(error) from error
        metadata = response.get("Metadata") or {}
        try:  # the part size the object was uploaded with (written by this uploader)
            part_size = int(metadata["akoflow-part-size"]) if "akoflow-part-size" in metadata else None
        except ValueError:
            part_size = None
        return RemoteObject(key=key, size=response.get("ContentLength"), checksums=_checksums_from(response),
                            version=response.get("VersionId"), uri=self.uri(key), source="head",
                            composite_part_size=part_size,
                            extra={"etag": response.get("ETag"),
                                   "declared_sha256": (response.get("Metadata") or {}).get("akoflow-sha256")})

    def _common_args(self, request: PutRequest) -> dict:
        args = {"Bucket": self.bucket, "Key": request.key,
                "Metadata": {"akoflow-sha256": request.local.sha256}}
        if request.content_type:
            args["ContentType"] = request.content_type
        if self.storage_class:
            args["StorageClass"] = self.storage_class
        if self.sse == "aes256":
            args["ServerSideEncryption"] = "AES256"
        elif self.sse == "kms":
            args["ServerSideEncryption"] = "aws:kms"
            args["SSEKMSKeyId"] = self.kms_key_id
        return args

    def _check_absent(self, request: PutRequest) -> None:
        if not request.overwrite and not self.conditional_writes and self.stat(request.key) is not None:
            raise ConflictError("object already exists")

    def put(self, request: PutRequest) -> RemoteObject:
        self._check_absent(request)
        if request.local.size >= self.multipart_threshold:
            return self._put_multipart(request)
        args = self._common_args(request)
        args["ChecksumSHA256"] = hex_to_b64(request.local.sha256)
        args["ContentLength"] = request.local.size
        if not request.overwrite and self.conditional_writes:
            args["IfNoneMatch"] = "*"
        try:
            with open(request.local.path, "rb") as body:
                response = self.client.put_object(Body=body, **args)
        except OSError as error:
            raise BackendError(f"cannot read local file: {error}") from error
        except Exception as error:  # noqa: BLE001
            raise translate(error) from error
        return RemoteObject(key=request.key, size=None, checksums=_checksums_from(response),
                            version=response.get("VersionId"), uri=self.uri(request.key),
                            source="upload-response", extra={"etag": response.get("ETag")})

    # ------------------------------------------------------------------ multipart
    def _load_state(self, path: Optional[str]) -> Optional[dict]:
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return None

    def _save_state(self, path: Optional[str], state: dict) -> None:
        if not path:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, path)

    def _drop_state(self, path: Optional[str]) -> None:
        if path and os.path.exists(path):
            os.unlink(path)

    def _abort(self, key: str, upload_id: str) -> None:
        try:
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
        except Exception as error:  # noqa: BLE001
            self._log(f"WARNING: could not abort multipart upload {upload_id} for {key}: {error}")

    def _confirmed_parts(self, state: dict, part_digests: list) -> Optional[dict]:
        """Ask S3 which parts of a saved upload really exist with the expected checksum."""
        confirmed, marker = {}, 0
        while True:
            try:
                kwargs = {"Bucket": self.bucket, "Key": state["key"], "UploadId": state["upload_id"]}
                if marker:
                    kwargs["PartNumberMarker"] = marker
                response = self.client.list_parts(**kwargs)
            except Exception as error:  # noqa: BLE001
                code, status = _error_info(error)
                if code == "NoSuchUpload" or status == 404:
                    return None
                raise translate(error) from error
            for part in response.get("Parts", []):
                number = int(part["PartNumber"])
                if 1 <= number <= len(part_digests) and part.get("ChecksumSHA256") == part_digests[number - 1]:
                    confirmed[str(number)] = {"ETag": part["ETag"], "ChecksumSHA256": part["ChecksumSHA256"]}
            if not response.get("IsTruncated"):
                return confirmed
            marker = response.get("NextPartNumberMarker") or 0

    def _put_multipart(self, request: PutRequest) -> RemoteObject:
        local, key = request.local, request.key
        expected_composite, part_digests = composite_for(local, self.part_size)
        total = max(1, math.ceil(local.size / self.part_size))
        if total > 10_000:
            raise UsageError(f"{key}: {total} parts exceed the S3 limit of 10000; increase transfer.part_size_mb")
        state = self._load_state(request.state_path)
        resumed = False
        if state and (state.get("bucket"), state.get("key"), state.get("sha256"), state.get("part_size")) == \
                (self.bucket, key, local.sha256, self.part_size):
            confirmed = self._confirmed_parts(state, part_digests)
            if confirmed is None:
                state = None
            else:
                state["parts"] = confirmed
                resumed = True
                self._log(f"  resuming multipart upload of {key}: {len(confirmed)}/{total} parts already stored")
        else:
            state = None
        if state is None:
            args = self._common_args(request)
            args["Metadata"]["akoflow-part-size"] = str(self.part_size)  # needed to verify the composite later
            args["ChecksumAlgorithm"] = "SHA256"
            try:
                created = self.client.create_multipart_upload(**args)
            except Exception as error:  # noqa: BLE001
                raise translate(error) from error
            state = {"bucket": self.bucket, "key": key, "upload_id": created["UploadId"], "sha256": local.sha256,
                     "size": local.size, "part_size": self.part_size, "parts": {}}
            self._save_state(request.state_path, state)
        upload_id = state["upload_id"]

        try:
            with open(local.path, "rb") as handle:
                for number in range(1, total + 1):
                    if str(number) in state["parts"]:
                        continue
                    handle.seek((number - 1) * self.part_size)
                    data = handle.read(self.part_size)
                    digest = part_digests[number - 1]
                    if base64.b64encode(hashlib.sha256(data).digest()).decode() != digest:
                        raise ChecksumMismatch(f"{key}: part {number} changed since hashing")

                    def send(data=data, number=number, digest=digest):
                        try:
                            return self.client.upload_part(Bucket=self.bucket, Key=key, UploadId=upload_id,
                                                           PartNumber=number, Body=data,
                                                           ContentLength=len(data), ChecksumSHA256=digest)
                        except Exception as error:  # noqa: BLE001
                            raise translate(error) from error

                    response = with_retries(send, self.part_retries, f"{key} part {number}")  # 1 by default
                    returned = response.get("ChecksumSHA256")
                    if returned and returned != digest:
                        raise ChecksumMismatch(f"{key}: S3 reported a different checksum for part {number}")
                    state["parts"][str(number)] = {"ETag": response["ETag"], "ChecksumSHA256": digest}
                    self._save_state(request.state_path, state)
            parts = [{"PartNumber": n, "ETag": state["parts"][str(n)]["ETag"],
                      "ChecksumSHA256": state["parts"][str(n)]["ChecksumSHA256"]} for n in range(1, total + 1)]
            complete_args = {"Bucket": self.bucket, "Key": key, "UploadId": upload_id,
                             "MultipartUpload": {"Parts": parts}}
            if not request.overwrite and self.conditional_writes:
                complete_args["IfNoneMatch"] = "*"
            try:
                response = self.client.complete_multipart_upload(**complete_args)
            except Exception as error:  # noqa: BLE001
                raise translate(error) from error
        except TransientError:
            if not request.state_path:
                # not resumable: nobody will ever complete these parts
                self._abort(key, upload_id)
            # otherwise keep the parts and the state: the next attempt resumes instead of starting over
            raise
        except (ConflictError, ChecksumMismatch, PermissionDenied, BackendError, UsageError, OSError):
            self._abort(key, upload_id)
            self._drop_state(request.state_path)
            raise
        self._drop_state(request.state_path)
        checksums = _checksums_from(response)
        return RemoteObject(key=key, size=None, checksums=checksums, version=response.get("VersionId"),
                            uri=self.uri(key), source="upload-response", composite_part_size=self.part_size,
                            extra={"etag": response.get("ETag"), "parts": total, "resumed": resumed,
                                   "expected_composite": expected_composite})
