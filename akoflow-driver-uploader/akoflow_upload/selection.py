"""Static and runtime file selection.

Pattern rules (close to .gitignore / rclone filters, and backward compatible with the
GCS uploader's ``--include``/``--exclude``):

* paths are relative to the source directory and always use ``/``;
* a pattern **without** ``/`` (``*.tmp``, ``.git``, ``*.zarr``) matches any single path
  component, i.e. a file name or the name of any directory above the file;
* a pattern **with** ``/`` is anchored at the source directory. It matches the file
  itself or any directory above it (``output/graphs`` selects everything beneath);
* ``*`` and ``?`` never cross ``/``; ``**`` crosses directories; ``[...]`` is a class.

Selection never follows symbolic links, never modifies files and records everything
it skipped, so the resolved selection can be written to the provenance manifest.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Iterable, Optional

from .errors import SelectionError

GLOB_CHARS = set("*?[")

# Never uploaded, whatever the configuration says.
ALWAYS_EXCLUDED = (
    ".akoflow-owner",
    ".akoflow-upload-state",
    ".akoflow-upload-staging",
    ".akoflow-uploads",              # upload records (akoflow.upload-record/v1), accumulated along the DAG
    "metadata_uploads.json",         # run view written by the uploader (akoflow.metadata-uploads/v1)
    ".git",
    "__pycache__",
)


@dataclasses.dataclass(frozen=True)
class FileIdentity:
    """Cheap fingerprint used to detect a file changing while it is processed."""

    size: int
    mtime_ns: int
    inode: int

    @classmethod
    def of(cls, path: str) -> "FileIdentity":
        info = os.stat(path, follow_symlinks=False)
        return cls(info.st_size, info.st_mtime_ns, info.st_ino)


@dataclasses.dataclass
class SelectedFile:
    relpath: str          # POSIX path relative to the source directory
    abspath: str
    size: int
    identity: FileIdentity
    origin: str = "static"  # static | runtime | explicit


@dataclasses.dataclass
class Selection:
    source_dir: str
    files: list
    skipped: list            # [{"path", "reason"}]
    empty_directories: list  # relative paths of directories with no files at all
    unmatched_patterns: list
    runtime: Optional[dict] = None  # {"file", "sha256", "mode", "entries"}

    def as_manifest(self) -> dict:
        return {
            "source_dir": self.source_dir,
            "selected": [f.relpath for f in self.files],
            "skipped": [dict(s, path=printable(s["path"])) for s in self.skipped],
            "empty_directories": [printable(d) for d in self.empty_directories],
            "unmatched_patterns": self.unmatched_patterns,
            "runtime": self.runtime,
        }


# --------------------------------------------------------------------------- patterns
def _translate(pattern: str) -> str:
    """Translate a glob into a regular expression body (no anchors)."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                # '**/' -> zero or more directories; '/**' at the end -> anything beneath;
                # a bare '**' -> anything.
                if pattern.startswith("**/", i):
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


class Pattern:
    def __init__(self, raw: str):
        text = raw.strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        text = text.rstrip("/")
        if not text:
            raise SelectionError(f"empty selection pattern: {raw!r}")
        if text.startswith("/") or ".." in text.split("/"):
            raise SelectionError(f"selection pattern must stay inside the source directory: {raw!r}")
        self.raw = raw
        self.text = text
        self.anchored = "/" in text
        body = _translate(text)
        if self.anchored:
            # the path itself, or anything beneath a matching directory
            self.regex = re.compile(r"\A" + body + r"(?:/.*)?\Z", re.DOTALL)
        else:
            self.regex = re.compile(r"\A" + body + r"\Z", re.DOTALL)

    def matches(self, relpath: str) -> bool:
        if self.anchored:
            return bool(self.regex.match(relpath))
        return any(self.regex.match(part) for part in relpath.split("/"))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Pattern({self.raw!r})"


def compile_patterns(values: Iterable[str]) -> list:
    return [Pattern(v) for v in values]


def is_glob(text: str) -> bool:
    return any(c in GLOB_CHARS for c in text)


def safe_relpath(entry: str, what: str) -> str:
    """Normalise a user-supplied relative path and refuse anything escaping the root."""
    text = entry.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise SelectionError(f"{what}: '{entry}' must be a relative path")
    parts = text.split("/")
    if any(p in ("..",) for p in parts):
        raise SelectionError(f"{what}: '{entry}' escapes the source directory")
    return "/".join(p for p in parts if p not in ("", "."))


# --------------------------------------------------------------------------- runtime manifests
def read_runtime_selection(path: Path) -> list:
    """Read a runtime selection written by the activity itself.

    Accepted formats: a text file with one relative path or pattern per line
    (``#`` comments allowed), a JSON list, or a JSON object ``{"files": [...]}``.
    """
    raw = path.read_text(encoding="utf-8")
    stripped = raw.lstrip()
    if path.suffix.lower() == ".json" or stripped.startswith(("[", "{")):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise SelectionError(f"runtime selection {path} is not valid JSON: {exc}") from exc
        if isinstance(data, dict):
            data = data.get("files")
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise SelectionError(
                f"runtime selection {path} must be a JSON list of paths or {{\"files\": [...]}}")
        return [x for x in data if x.strip()]
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


# --------------------------------------------------------------------------- walking
def _walk(root: str, excludes: list, skipped: list, empty_dirs: list) -> dict:
    """Return {relpath: abspath} for regular files under root not matched by excludes."""
    found: dict = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        kept = []
        for name in sorted(dirnames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            absolute = os.path.join(dirpath, name)
            if os.path.islink(absolute):
                skipped.append({"path": rel, "reason": "symbolic link (not followed)"})
                continue
            if any(p.matches(rel) for p in excludes):
                continue
            kept.append(name)
        dirnames[:] = kept
        if not filenames and not kept and rel_dir:
            empty_dirs.append(rel_dir)
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            absolute = os.path.join(dirpath, name)
            if any(p.matches(rel) for p in excludes):
                continue
            if not _utf8(rel):
                skipped.append({"path": printable(rel),
                                "reason": "file name is not valid UTF-8 (cannot be an object name)"})
                continue
            if os.path.islink(absolute):
                skipped.append({"path": rel, "reason": "symbolic link (not followed)"})
                continue
            if not os.path.isfile(absolute):
                skipped.append({"path": rel, "reason": "not a regular file"})
                continue
            found[rel] = absolute
    return found


def select_files(
    source_dir: str,
    *,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
    files: Iterable[str] = (),
    runtime_file: Optional[str] = None,
    runtime_mode: str = "restrict",
    runtime_optional: bool = False,
    extra_excluded_paths: Iterable[str] = (),
) -> Selection:
    """Resolve the selection rules into a concrete, sorted list of files.

    ``files`` entries without glob characters are *explicit*: they must exist (a missing
    explicit file is an error, never silently ignored). Entries with glob characters behave
    like ``include`` patterns. When no include rule is given, every file is selected.
    """
    root = os.path.abspath(source_dir)
    if not os.path.isdir(root):
        raise SelectionError(f"source directory does not exist: {source_dir}")

    include_patterns = compile_patterns(include)
    explicit: list = []
    for entry in files:
        if is_glob(entry):
            include_patterns.append(Pattern(entry))
        else:
            explicit.append(safe_relpath(entry, "selection.files"))
    exclude_patterns = compile_patterns(list(ALWAYS_EXCLUDED) + list(exclude))

    extra_abs = {os.path.abspath(p) for p in extra_excluded_paths if p}
    skipped: list = []
    empty_dirs: list = []
    everything = _walk(root, exclude_patterns, skipped, empty_dirs)
    everything = {rel: ab for rel, ab in everything.items() if os.path.abspath(ab) not in extra_abs}

    selected: dict = {}
    origins: dict = {}
    if not include_patterns and not explicit:
        selected = dict(everything)
        origins = {rel: "static" for rel in selected}
    else:
        for rel, ab in everything.items():
            if any(p.matches(rel) for p in include_patterns):
                selected[rel] = ab
                origins[rel] = "static"
        for rel in explicit:
            absolute = os.path.join(root, *rel.split("/"))
            if not os.path.lexists(absolute):
                raise SelectionError(f"selection.files: '{rel}' does not exist in {source_dir}")
            _check_no_links(root, rel)
            if not (os.path.isdir(absolute) or stat.S_ISREG(os.lstat(absolute).st_mode)):
                raise SelectionError(f"selection.files: '{rel}' is not a regular file or directory")
            blocking = next((p.raw for p in exclude_patterns if p.matches(rel)), None)
            if blocking is not None:
                raise SelectionError(f"selection.files: '{rel}' is excluded by pattern '{blocking}'")
            if os.path.isdir(absolute):
                beneath = {r: a for r, a in everything.items() if r.startswith(rel + "/")}
                if not beneath:
                    skipped.append({"path": rel, "reason": "explicitly listed directory contains no files"})
                for r, a in beneath.items():
                    selected[r] = a
                    origins[r] = "explicit"
            else:
                selected[rel] = absolute
                origins[rel] = "explicit"

    unmatched = [p.raw for p in include_patterns if not any(p.matches(r) for r in everything)]

    runtime_info = None
    if runtime_file:
        runtime_path = Path(runtime_file)
        if not runtime_path.is_absolute():
            runtime_path = Path(root) / runtime_path
        if not runtime_path.is_file():
            if not runtime_optional:
                raise SelectionError(f"runtime selection file not found: {runtime_file}")
            runtime_info = {"file": runtime_file, "present": False, "mode": runtime_mode}
        else:
            selected, origins, runtime_info = _apply_runtime(
                root, runtime_path, runtime_mode, everything, selected, origins, exclude_patterns)
            runtime_info["file"] = runtime_file
        # the runtime selection file itself is provenance, never payload by accident
        rel_rt = os.path.relpath(runtime_path, root).replace(os.sep, "/")
        if rel_rt in selected and origins.get(rel_rt) != "explicit":
            selected.pop(rel_rt)

    _check_name_collisions(selected)

    result_files = []
    for rel in sorted(selected):
        ab = selected[rel]
        identity = FileIdentity.of(ab)
        result_files.append(SelectedFile(rel, ab, identity.size, identity, origins.get(rel, "static")))
    return Selection(source_dir=source_dir, files=result_files, skipped=sorted(skipped, key=lambda s: s["path"]),
                     empty_directories=sorted(empty_dirs), unmatched_patterns=unmatched, runtime=runtime_info)


def _apply_runtime(root, runtime_path, mode, everything, selected, origins, exclude_patterns):
    import hashlib

    entries = read_runtime_selection(runtime_path)
    sha = hashlib.sha256(runtime_path.read_bytes()).hexdigest()
    runtime_selected: dict = {}
    missing: list = []
    for entry in entries:
        if is_glob(entry):
            pattern = Pattern(entry)
            hits = {r: a for r, a in everything.items() if pattern.matches(r)}
            if not hits:
                missing.append(entry)
            runtime_selected.update(hits)
            continue
        rel = safe_relpath(entry, f"runtime selection {runtime_path.name}")
        if rel in everything:
            runtime_selected[rel] = everything[rel]
            continue
        beneath = {r: a for r, a in everything.items() if r.startswith(rel + "/")}
        if beneath:
            runtime_selected.update(beneath)
        else:
            blocking = next((p.raw for p in exclude_patterns if p.matches(rel)), None)
            missing.append(entry + (f" (excluded by '{blocking}')" if blocking else ""))
    if missing:
        raise SelectionError("runtime selection lists paths that are not available: " + ", ".join(missing))
    if mode == "restrict":
        new = {r: a for r, a in selected.items() if r in runtime_selected}
    elif mode == "extend":
        new = dict(selected)
        new.update(runtime_selected)
    elif mode == "replace":
        new = dict(runtime_selected)
    else:  # validated earlier; defensive
        raise SelectionError(f"unknown runtime selection mode: {mode}")
    new_origins = {}
    for rel in new:
        new_origins[rel] = origins.get(rel, "runtime") if rel in selected else "runtime"
    info = {"present": True, "sha256": sha, "mode": mode, "entries": entries}
    return new, new_origins, info


def printable(text: str) -> str:
    """A name that can always be written to JSON: undecodable bytes become U+FFFD."""
    return text if _utf8(text) else text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _check_no_links(root: str, rel: str) -> None:
    """Refuse explicit paths that pass through a symbolic link at any level: following one
    could publish data from outside the source directory."""
    current = root
    for part in rel.split("/"):
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise SelectionError(f"selection.files: '{rel}' goes through the symbolic link "
                                 f"'{os.path.relpath(current, root)}' (links are never followed)")
    real_root = os.path.realpath(root)
    if not os.path.realpath(current).startswith(real_root + os.sep):
        raise SelectionError(f"selection.files: '{rel}' resolves outside the source directory")


def _check_name_collisions(selected: dict) -> None:
    """Two different files whose names only differ by Unicode normalisation would land on
    visually identical object names; refuse instead of guessing."""
    seen: dict = {}
    for rel in selected:
        key = unicodedata.normalize("NFC", rel)
        if key in seen and seen[key] != rel:
            raise SelectionError(
                f"'{seen[key]}' and '{rel}' differ only by Unicode normalisation; rename one of them")
        seen[key] = rel
