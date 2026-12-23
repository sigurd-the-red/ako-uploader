"""In-memory stand-ins for the boto3 S3 client and the google-cloud-storage client.

They implement the subset of each API the backends call, with the server-side behaviour
that matters for integrity: S3 validates ``ChecksumSHA256`` and computes COMPOSITE
multipart checksums, honours ``If-None-Match: *``; GCS computes MD5/CRC32C, honours
``if_generation_match=0``. They are NOT the real services – see the README for the
integration checks to run against MinIO/LocalStack and fake-gcs-server.
"""
from __future__ import annotations

import base64
import hashlib
import threading

from akoflow_upload.integrity import Crc32c


# --------------------------------------------------------------------------- S3
class FakeClientError(Exception):
    def __init__(self, code: str, status: int, message: str = ""):
        super().__init__(f"{code}: {message or code}")
        self.response = {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}}


def _b64sha(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


class FakeS3:
    def __init__(self, conditional_writes: bool = True):
        self.objects: dict = {}      # key -> {"data", "checksum", "version", "metadata"}
        self.uploads: dict = {}      # upload_id -> {"key", "parts": {n: (data, checksum, etag)}}
        self.calls: list = []
        self.faults: list = []       # [{"op", "count", "error": exc}]
        self.conditional_writes = conditional_writes
        self.corrupt_reported_checksum = False
        self.lock = threading.Lock()
        self._next = 0

    def _fault(self, op: str, **context):
        self.calls.append((op, context))
        for fault in self.faults:
            if fault["op"] == op and fault["count"] > 0 and fault.get("when", lambda c: True)(context):
                fault["count"] -= 1
                raise fault["error"]

    def _version(self) -> str:
        self._next += 1
        return f"v{self._next}"

    def head_bucket(self, Bucket):
        self._fault("head_bucket")
        return {}

    def head_object(self, Bucket, Key, ChecksumMode=None):
        self._fault("head_object", key=Key)
        obj = self.objects.get(Key)
        if obj is None:
            raise FakeClientError("404", 404, "Not Found")
        response = {"ContentLength": len(obj["data"]), "ETag": '"etag-not-md5"', "VersionId": obj["version"],
                    "Metadata": obj["metadata"]}
        if ChecksumMode == "ENABLED" and obj["checksum"]:
            response["ChecksumSHA256"] = obj["checksum"]
        return response

    def put_object(self, Bucket, Key, Body, ContentLength, ChecksumSHA256=None, IfNoneMatch=None, Metadata=None,
                   **extra):
        self._fault("put_object", key=Key, extra=extra)
        data = Body.read()
        if len(data) != ContentLength:
            raise FakeClientError("IncompleteBody", 400)
        if ChecksumSHA256 and _b64sha(data) != ChecksumSHA256:
            raise FakeClientError("BadDigest", 400, "checksum mismatch")
        if IfNoneMatch is not None and not self.conditional_writes:
            raise FakeClientError("NotImplemented", 501)
        with self.lock:
            if IfNoneMatch == "*" and Key in self.objects:
                raise FakeClientError("PreconditionFailed", 412)
            version = self._version()
            checksum = _b64sha(data)
            self.objects[Key] = {"data": data, "checksum": checksum, "version": version, "metadata": Metadata or {},
                                 "extra": extra}
        reported = base64.b64encode(b"\0" * 32).decode() if self.corrupt_reported_checksum else checksum
        return {"ETag": '"x"', "ChecksumSHA256": reported, "VersionId": version}

    def create_multipart_upload(self, Bucket, Key, ChecksumAlgorithm=None, Metadata=None, **extra):
        self._fault("create_multipart_upload", key=Key)
        upload_id = f"up-{len(self.uploads) + 1}"
        self.uploads[upload_id] = {"key": Key, "parts": {}, "metadata": Metadata or {}, "extra": extra}
        return {"UploadId": upload_id}

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body, ContentLength, ChecksumSHA256):
        self._fault("upload_part", key=Key, part=PartNumber)
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise FakeClientError("NoSuchUpload", 404)
        if _b64sha(Body) != ChecksumSHA256:
            raise FakeClientError("BadDigest", 400)
        etag = f'"etag-{PartNumber}"'
        upload["parts"][PartNumber] = (Body, ChecksumSHA256, etag)
        return {"ETag": etag, "ChecksumSHA256": ChecksumSHA256}

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker=0):
        self._fault("list_parts", key=Key)
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise FakeClientError("NoSuchUpload", 404)
        parts = [{"PartNumber": n, "ETag": e, "ChecksumSHA256": c}
                 for n, (_, c, e) in sorted(upload["parts"].items()) if n > PartNumberMarker]
        return {"Parts": parts, "IsTruncated": False}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch=None):
        self._fault("complete_multipart_upload", key=Key)
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise FakeClientError("NoSuchUpload", 404)
        parts = MultipartUpload["Parts"]
        numbers = [p["PartNumber"] for p in parts]
        if numbers != list(range(1, len(parts) + 1)):
            raise FakeClientError("InvalidPartOrder", 400)
        for p in parts:
            stored = upload["parts"].get(p["PartNumber"])
            if stored is None or stored[2] != p["ETag"] or stored[1] != p["ChecksumSHA256"]:
                raise FakeClientError("InvalidPart", 400)
        with self.lock:
            if IfNoneMatch == "*" and Key in self.objects:
                raise FakeClientError("PreconditionFailed", 412)
            data = b"".join(upload["parts"][n][0] for n in numbers)
            digests = b"".join(hashlib.sha256(upload["parts"][n][0]).digest() for n in numbers)
            composite = base64.b64encode(hashlib.sha256(digests).digest()).decode() + f"-{len(parts)}"
            version = self._version()
            self.objects[Key] = {"data": data, "checksum": composite, "version": version,
                                 "metadata": upload["metadata"], "extra": upload["extra"]}
            del self.uploads[UploadId]
        return {"ETag": '"multi-etag-2"', "ChecksumSHA256": composite, "VersionId": version}

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        self.calls.append(("abort_multipart_upload", {"key": Key}))
        self.uploads.pop(UploadId, None)
        return {}


# --------------------------------------------------------------------------- GCS
class GPreconditionFailed(Exception):
    pass


class GForbidden(Exception):
    pass


class GNotFound(Exception):
    pass


class GConflict(Exception):
    pass


class GServiceUnavailable(Exception):
    pass


class GDataCorruption(Exception):
    pass


def gcs_exceptions():
    from akoflow_upload.backends.gcs import GoogleExceptions

    return GoogleExceptions(PreconditionFailed=GPreconditionFailed, Forbidden=GForbidden, NotFound=GNotFound,
                            Conflict=GConflict, DataCorruption=GDataCorruption,
                            transient=(GServiceUnavailable, ConnectionError))


class FakeBlob:
    def __init__(self, bucket: "FakeBucket", name: str, chunk_size=None, kms_key_name=None):
        self._bucket, self.name = bucket, name
        self.chunk_size, self.kms_key_name = chunk_size, kms_key_name
        self.size = self.md5_hash = self.crc32c = self.generation = None
        self.metadata = None

    def upload_from_filename(self, filename, content_type=None, if_generation_match=None, checksum=None, timeout=None):
        store = self._bucket.store
        store.calls.append(("upload", self.name, if_generation_match, checksum))
        for fault in store.faults:
            if fault["op"] == "upload" and fault["count"] > 0:
                fault["count"] -= 1
                raise fault["error"]
        with open(filename, "rb") as handle:
            data = handle.read()
        with store.lock:
            if if_generation_match == 0 and self.name in store.objects:
                raise GPreconditionFailed("412 conditionNotMet")
            store.generation += 1
            crc = Crc32c()
            crc.update(data)
            obj = {"data": data, "generation": store.generation, "metadata": dict(self.metadata or {}),
                   "md5": None if store.composite else base64.b64encode(hashlib.md5(data).digest()).decode(),
                   "crc32c": base64.b64encode(crc.digest()).decode(), "kms": self.kms_key_name}
            if store.corrupt:
                obj["md5"] = base64.b64encode(b"\0" * 16).decode()
            store.objects[self.name] = obj
        self._fill(obj)

    def _fill(self, obj):
        self.size, self.md5_hash, self.crc32c = len(obj["data"]), obj["md5"], obj["crc32c"]
        self.generation, self.metadata = obj["generation"], obj["metadata"]


class FakeBucket:
    def __init__(self, store: "FakeGCS", name: str):
        self.store, self.name = store, name

    def blob(self, name, chunk_size=None, kms_key_name=None):
        return FakeBlob(self, name, chunk_size, kms_key_name)

    def get_blob(self, name):
        self.store.calls.append(("get", name))
        if self.store.stat_forbidden:
            raise GForbidden("403")
        obj = self.store.objects.get(name)
        if obj is None:
            return None
        blob = FakeBlob(self, name)
        blob._fill(obj)
        return blob


class FakeGCS:
    def __init__(self):
        self.objects: dict = {}
        self.calls: list = []
        self.faults: list = []
        self.generation = 1000
        self.composite = False      # objects without MD5 (like composite objects)
        self.corrupt = False        # server reports a wrong MD5
        self.stat_forbidden = False
        self.lock = threading.Lock()
        self.buckets = {"lab-data"}

    def lookup_bucket(self, name):
        return FakeBucket(self, name) if name in self.buckets else None

    def bucket(self, name):
        return FakeBucket(self, name)

    def create_bucket(self, name, project=None):
        self.buckets.add(name)
        return FakeBucket(self, name)
