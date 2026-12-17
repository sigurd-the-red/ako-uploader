"""Packaging (combining files) and compression (making bytes smaller), kept separate.

* ``archive``: ``none`` (default: every file stays an individually addressable object),
  ``zip``, ``tar``.
* ``compression``: ``none``, ``auto``, ``deflate`` (zip), ``gzip`` (tar / single files),
  ``zstd`` (tar / single files; needs the ``zstandard`` package).

``auto`` compresses only what is worth compressing: files with already-compressed formats
(JPEG, PNG, Parquet, gzip, …) are stored as they are, and other files are sampled — if
the first 256 KiB do not shrink by at least 5 %, they are stored too. In ZIP this is
decided per entry, which keeps random access cheap.

Archives are deterministic (sorted members, fixed timestamps and ownership, no symlinks)
so that identical inputs produce byte-identical archives: identical SHA-256, resumable
multipart uploads, content deduplication across runs.

Directories that must stay randomly accessible – Zarr stores by default – are never put
into an archive (``keep_loose``).
"""
from __future__ import annotations

import gzip
import os
import stat
import tarfile
import zipfile
import zlib
from typing import Iterable, Optional

from .errors import PreparationError, UsageError

ALREADY_COMPRESSED = {
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".zstd", ".7z", ".rar", ".lz4", ".br",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".jp2",
    ".mp3", ".mp4", ".m4a", ".mkv", ".mov", ".webm", ".ogg", ".flac",
    ".parquet", ".orc", ".avro", ".pdf", ".docx", ".xlsx", ".pptx", ".npz",
}
SAMPLE_BYTES = 256 * 1024
MIN_SAVING = 0.05
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

ARCHIVES = ("none", "zip", "tar")
COMPRESSIONS = ("none", "auto", "deflate", "gzip", "zstd")


def zstd_available() -> bool:
    try:
        import zstandard  # noqa: F401  type: ignore
        return True
    except ImportError:
        return False


def validate(archive: str, compression: str) -> None:
    if archive not in ARCHIVES:
        raise UsageError(f"packaging.archive must be one of {ARCHIVES}, got {archive!r}")
    if compression not in COMPRESSIONS:
        raise UsageError(f"packaging.compression must be one of {COMPRESSIONS}, got {compression!r}")
    if archive == "zip" and compression in ("gzip", "zstd"):
        raise UsageError("zip archives support compression none, deflate or auto (not gzip/zstd); "
                         "use archive: tar for gzip or zstd")
    if archive in ("tar", "none") and compression == "auto":
        raise UsageError("compression auto is decided per entry and only exists for archive: zip; "
                         "use gzip/zstd (incompressible files are skipped anyway) or none")
    if archive in ("tar", "none") and compression == "deflate":
        raise UsageError("compression deflate is only meaningful with archive: zip; use gzip for tar")
    if compression == "zstd" and not zstd_available():
        raise UsageError("compression zstd needs the 'zstandard' package (pip install zstandard); "
                         "use gzip or install it in the uploader image")


def worth_compressing(path: str) -> tuple:
    """Return (decision, reason)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in ALREADY_COMPRESSED:
        return False, f"already-compressed format ({ext})"
    size = os.path.getsize(path)
    if size == 0:
        return False, "empty file"
    with open(path, "rb") as handle:
        sample = handle.read(SAMPLE_BYTES)
    packed = len(zlib.compress(sample, 1))
    ratio = packed / max(1, len(sample))
    if ratio > 1 - MIN_SAVING:
        return False, f"sample did not compress (ratio {ratio:.2f})"
    return True, f"sample ratio {ratio:.2f}"


# --------------------------------------------------------------------------- archives
def _member_name(relpath: str) -> str:
    parts = relpath.split("/")
    if relpath.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise PreparationError(f"unsafe archive member name: {relpath!r}")
    return relpath


def build_zip(members: list, out_path: str, compression: str, level: int = 6) -> list:
    """members: [(relpath, abspath)]. Returns per-member records."""
    records = []
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with zipfile.ZipFile(out_path, "w", allowZip64=True) as archive:
        for relpath, abspath in sorted(members):
            name = _member_name(relpath)
            if compression == "deflate":
                compress, reason = True, "requested"
            elif compression == "auto":
                compress, reason = worth_compressing(abspath)
            else:
                compress, reason = False, "compression none"
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
            try:
                info.compress_level = level    # Python >= 3.13
            except AttributeError:
                info._compresslevel = level    # Python <= 3.12 (ZipInfo uses __slots__)
            with open(abspath, "rb") as src, archive.open(info, "w", force_zip64=True) as dst:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    dst.write(chunk)
            records.append({"member": name, "compressed": compress, "reason": reason})
    return records


def build_tar(members: list, out_path: str, compression: str, level: Optional[int] = None) -> list:
    """Deterministic tar, optionally gzip- or zstd-compressed as a whole."""
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    records = []
    raw = open(out_path, "wb")
    try:
        if compression == "gzip":
            stream = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0,
                                   compresslevel=level or 6)
        elif compression == "zstd":
            import zstandard  # type: ignore

            stream = zstandard.ZstdCompressor(level=level or 3, write_checksum=True).stream_writer(
                raw, closefd=False)
        else:
            stream = raw
        with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for relpath, abspath in sorted(members):
                name = _member_name(relpath)
                info = tarfile.TarInfo(name)
                info.size = os.path.getsize(abspath)
                info.mtime, info.mode, info.uid, info.gid = 0, 0o644, 0, 0
                info.uname = info.gname = ""
                with open(abspath, "rb") as src:
                    archive.addfile(info, src)
                records.append({"member": name, "compressed": compression in ("gzip", "zstd"),
                                "reason": "whole-archive " + compression if compression != "none" else "none"})
        if stream is not raw:
            stream.close()
    finally:
        raw.close()
    return records


def compress_single(src: str, dst: str, compression: str, level: Optional[int] = None) -> None:
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(src, "rb") as source, open(dst, "wb") as raw:
        if compression == "gzip":
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=level or 6) as out:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    out.write(chunk)
        elif compression == "zstd":
            import zstandard  # type: ignore

            zstandard.ZstdCompressor(level=level or 3, write_checksum=True).copy_stream(source, raw)
        else:  # pragma: no cover - guarded by validate()
            raise UsageError(f"unsupported single-file compression {compression}")


def archive_extension(archive: str, compression: str) -> str:
    if archive == "zip":
        return ".zip"
    return {"gzip": ".tar.gz", "zstd": ".tar.zst"}.get(compression, ".tar")


# --------------------------------------------------------------------------- safe extraction
def safe_extract(archive_path: str, destination: str) -> list:
    """Extract a ZIP or TAR archive refusing absolute paths, '..', links and devices.

    Provided for consumers and tests; the uploader never extracts what it uploads.
    """
    destination = os.path.realpath(destination)
    os.makedirs(destination, exist_ok=True)
    extracted = []

    def target_for(name: str) -> str:
        normalized = name.replace("\\", "/")
        if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
            raise PreparationError(f"archive member has an absolute path: {name!r}")
        if ".." in normalized.split("/"):
            raise PreparationError(f"archive member escapes the destination: {name!r}")
        target = os.path.realpath(os.path.join(destination, normalized))
        if target != destination and not target.startswith(destination + os.sep):
            raise PreparationError(f"archive member escapes the destination: {name!r}")
        return target

    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise PreparationError(f"archive member is a symbolic link: {info.filename!r}")
                target = target_for(info.filename)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(info) as src, open(target, "wb") as dst:
                    for chunk in iter(lambda: src.read(1024 * 1024), b""):
                        dst.write(chunk)
                extracted.append(info.filename)
        return extracted
    with _open_tar(archive_path) as archive:
        for member in archive:
            if not (member.isfile() or member.isdir()):
                raise PreparationError(f"archive member is not a regular file or directory: {member.name!r}")
            target = target_for(member.name)
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = archive.extractfile(member)
            with src, open(target, "wb") as dst:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    dst.write(chunk)
            extracted.append(member.name)
    return extracted


def _open_tar(path: str):
    with open(path, "rb") as handle:
        magic = handle.read(4)
    if magic == b"\x28\xb5\x2f\xfd":  # zstd frame
        import zstandard  # type: ignore

        reader = zstandard.ZstdDecompressor().stream_reader(open(path, "rb"))
        return tarfile.open(fileobj=reader, mode="r|")
    return tarfile.open(path, mode="r:*")


def list_members(archive_path: str) -> list:
    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as archive:
            return [i.filename for i in archive.infolist()]
    with _open_tar(archive_path) as archive:
        return [m.name for m in archive]


def read_member(archive_path: str, name: str) -> bytes:
    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as archive:
            return archive.read(name)
    with _open_tar(archive_path) as archive:
        for member in archive:
            if member.name == name:
                return archive.extractfile(member).read()
    raise KeyError(name)


def group_members(files: Iterable, keep_loose_patterns: list) -> tuple:
    """Split prepared files into (archived, loose) according to keep_loose patterns."""
    archived, loose = [], []
    for item in files:
        if any(p.matches(item.relpath) for p in keep_loose_patterns):
            loose.append(item)
        else:
            archived.append(item)
    return archived, loose


__all__ = ["validate", "worth_compressing", "build_zip", "build_tar", "compress_single",
           "safe_extract", "list_members", "read_member", "archive_extension", "group_members",
           "zstd_available"]
