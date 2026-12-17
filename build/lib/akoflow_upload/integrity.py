"""Checksums and verification shared by every backend.

SHA-256 is the AkôFlow content identity (it is also what the daemon records in its
artifact manifests). Backends report the checksums *they* computed in their own
encodings; :func:`verify_remote` compares whatever the backend offers against the
local file, strongest method first, and says exactly how the comparison was made.

Notes that matter for correctness:

* An S3 ETag is not an MD5 for multipart or SSE-KMS objects; ETags are never used here.
* S3 SHA-256 on multipart uploads is a *composite* checksum (checksum of the part
  checksums, suffixed ``-N``). It can only be compared with the same composite computed
  locally with the same part size: :func:`s3_composite_sha256`.
* GCS composite objects have no MD5; CRC32C is then the only server checksum.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
from typing import Optional

CHUNK = 1024 * 1024

# Methods ordered from strongest to weakest.
STRONG_METHODS = ("sha256", "sha512", "sha256-composite", "sha1", "md5", "crc32c")
STRENGTH = {m: i for i, m in enumerate(STRONG_METHODS + ("size",))}


# --------------------------------------------------------------------------- CRC32C
def _crc32c_table():
    poly = 0x82F63B78
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ poly if crc & 1 else crc >> 1
        table.append(crc)
    return table


_CRC_TABLE = None


class Crc32c:
    """CRC32C (Castagnoli), using google-crc32c when installed and a pure-Python
    table implementation otherwise (correct but slow: a few MB/s)."""

    def __init__(self):
        try:
            import google_crc32c  # type: ignore

            self._impl = google_crc32c.Checksum()
            self._fast = True
        except ImportError:
            global _CRC_TABLE
            if _CRC_TABLE is None:
                _CRC_TABLE = _crc32c_table()
            self._crc = 0xFFFFFFFF
            self._fast = False

    def update(self, data: bytes) -> None:
        if self._fast:
            self._impl.update(data)
            return
        crc, table = self._crc, _CRC_TABLE
        for byte in data:
            crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
        self._crc = crc

    def digest(self) -> bytes:
        if self._fast:
            return self._impl.digest()
        return (self._crc ^ 0xFFFFFFFF).to_bytes(4, "big")


# --------------------------------------------------------------------------- local digests
@dataclasses.dataclass
class LocalDigests:
    path: str
    size: int
    sha256: str                       # hex
    extra: dict = dataclasses.field(default_factory=dict)  # lazily computed: md5, sha1, sha512, crc32c

    def get(self, method: str) -> str:
        """Return the local value of ``method`` in canonical encoding (hex, or base64
        for crc32c), computing and caching it on first use."""
        if method == "sha256":
            return self.sha256
        if method not in self.extra:
            self.extra.update(hash_file(self.path, (method,)).extra)
        return self.extra[method]


def hash_file(path: str, extra: tuple = ("md5",)) -> LocalDigests:
    """Hash a file in one pass: SHA-256 always, plus the requested extra algorithms."""
    sha = hashlib.sha256()
    others = {}
    for name in extra:
        if name == "sha256":
            continue
        if name == "crc32c":
            others[name] = Crc32c()
        elif name == "md5":
            others[name] = hashlib.md5(usedforsecurity=False)
        else:
            others[name] = hashlib.new(name)
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            size += len(chunk)
            sha.update(chunk)
            for h in others.values():
                h.update(chunk)
    computed = {}
    for name, h in others.items():
        computed[name] = base64.b64encode(h.digest()).decode("ascii") if name == "crc32c" else h.hexdigest()
    return LocalDigests(path=path, size=size, sha256=sha.hexdigest(), extra=computed)


def s3_composite_sha256(path: str, part_size: int) -> tuple:
    """Return (composite value "base64-N", [base64 part digests]) exactly as S3 computes a
    COMPOSITE SHA-256 for a multipart upload with fixed ``part_size`` parts."""
    digests = []
    with open(path, "rb") as handle:
        while True:
            part = handle.read(part_size)
            if not part and digests:
                break
            digests.append(hashlib.sha256(part).digest())
            if len(part) < part_size:
                break
    combined = hashlib.sha256(b"".join(digests)).digest()
    value = base64.b64encode(combined).decode("ascii") + f"-{len(digests)}"
    return value, [base64.b64encode(d).decode("ascii") for d in digests]


def composite_for(local: "LocalDigests", part_size: int) -> tuple:
    """s3_composite_sha256 cached on the LocalDigests, so a large file is not re-read for
    every comparison of the same upload."""
    key = f"sha256-composite@{part_size}"
    if key not in local.extra:
        local.extra[key] = s3_composite_sha256(local.path, part_size)
    return local.extra[key]


# --------------------------------------------------------------------------- encodings
def b64_to_hex(value: str) -> str:
    return base64.b64decode(value).hex()


def hex_to_b64(value: str) -> str:
    return base64.b64encode(bytes.fromhex(value)).decode("ascii")


def normalize(method: str, value: str) -> Optional[str]:
    """Canonical encoding: lowercase hex for md5/sha*, base64 for crc32c, as-is for
    composite values. Accepts hex or base64 input. Returns None if unparseable."""
    if value is None:
        return None
    value = value.strip().strip('"')
    if method in ("crc32c", "sha256-composite"):
        return value
    lengths = {"md5": 32, "sha1": 40, "sha256": 64, "sha512": 128}
    expected = lengths.get(method)
    if expected and len(value) == expected:
        try:
            int(value, 16)
            return value.lower()
        except ValueError:
            pass
    try:
        raw = base64.b64decode(value, validate=True)
        if expected and len(raw) * 2 == expected:
            return raw.hex()
    except (binascii.Error, ValueError):
        pass
    return None


# --------------------------------------------------------------------------- verification
@dataclasses.dataclass
class Verification:
    status: str                 # verified | size-only | mismatch | unverified | not-performed
    method: Optional[str] = None
    expected: Optional[str] = None
    actual: Optional[str] = None
    detail: Optional[str] = None
    source: Optional[str] = None  # where the remote value came from (e.g. "upload-response", "head")

    def as_dict(self) -> dict:
        return {k: v for k, v in dataclasses.asdict(self).items() if v is not None}

    @property
    def ok(self) -> bool:
        return self.status in ("verified", "size-only")


def verify_remote(local: LocalDigests, remote_size: Optional[int], remote_checksums: dict,
                  *, composite_part_size: Optional[int] = None, source: str = "",
                  allow_size_only: bool = True) -> Verification:
    """Compare a remote object's size and checksums with the local file.

    The strongest checksum offered by the backend is used. A size mismatch always fails.
    Without any checksum the result is ``size-only`` (or ``unverified`` when
    ``allow_size_only`` is False) – never ``verified``.
    """
    if remote_size is not None and remote_size != local.size:
        return Verification("mismatch", "size", str(local.size), str(remote_size),
                            "remote size differs from local size", source)
    offered = sorted((m for m in remote_checksums if remote_checksums[m] and m in STRENGTH and m != "size"),
                     key=lambda m: STRENGTH[m])
    for method in offered:
        remote_value = remote_checksums[method]
        if method == "sha256-composite":
            actual = remote_value.strip().strip('"')
            parts_expected = max(1, -(-local.size // composite_part_size)) if composite_part_size else None
            if not parts_expected or not actual.endswith(f"-{parts_expected}"):
                # uploaded with another part size: the composite cannot be recomputed here
                continue
            expected, _ = composite_for(local, composite_part_size)
        else:
            actual = normalize(method, remote_value)
            if actual is None:
                continue
            expected = local.get(method)
        if expected == actual:
            return Verification("verified", method, expected, actual, None, source)
        return Verification("mismatch", method, expected, actual,
                            f"remote {method} differs from local {method}", source)
    if remote_size is None:
        return Verification("unverified", None, None, None, "backend reported neither size nor checksum", source)
    if allow_size_only:
        return Verification("size-only", "size", str(local.size), str(remote_size),
                            "backend reported no usable checksum; only the size was compared", source)
    return Verification("unverified", "size", str(local.size), str(remote_size),
                        "no usable checksum and size-only verification is not allowed", source)
