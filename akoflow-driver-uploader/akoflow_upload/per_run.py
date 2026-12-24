"""Per-run fields: values in a JSON result that change with every run although the result does not.

A date such as ``metadata.generated_at`` makes two equal results different files, so every run stores
its own copy. ``serialization.per_run_fields`` names such fields. The uploaded copy has them blank, and
what was taken out goes into the upload record, hence into AkôHub: equal results are one stored file,
and every run still knows its own values.

Only the characters of the value are taken out; every other byte stays as it was:

* a text keeps its quotes: ``"generated_at": "2026-12-21T11:08:13Z"`` becomes ``"generated_at": ""``;
* a number, ``true`` or ``false`` becomes ``null``.

So the copy is still valid JSON with the same fields, and putting the characters back gives the run's
own file again, byte for byte (:func:`restored_sha256`; the pipeline checks this before it uploads).
The file in the workspace is never changed. Nothing is guessed: when a file is not one JSON object, or
a field is not one plain value, it is left alone and the reason is reported.
"""
from __future__ import annotations

import codecs
import dataclasses
import hashlib
import json
import mmap
import os
import re

MAX_CHARACTERS = 2048  # enough for a date, an id or a host name; AkôHub refuses longer values

_SPACE = re.compile(rb"[ \t\r\n]*")
_WORD = re.compile(rb'[^\s"{}\[\]:,]+')  # a number, true, false, null (and NaN, Infinity: Python writes them)
_PLAIN = re.compile(rb'[^"\\]*')
_NESTED = re.compile(rb'"[^"\\]*"|[{}\[\]"]')  # a text without escapes, a bracket, or the start of another text
_QUOTE = ord('"')


@dataclasses.dataclass
class Blanked:
    taken: dict     # {field: the characters taken out, exactly as they stood in the file}
    present: set    # the fields the file has, also those that were blank already
    problems: list  # why something was left in the file


class _NotOneObject(ValueError):
    pass


def blank(source: str, target: str, fields: list) -> Blanked:
    """Write ``source`` to ``target`` with ``fields`` (dotted names of object keys) blank.
    ``target`` is written only when something was taken out."""
    view = _view(source)
    try:
        found = _find(view, fields)
        taken, cuts, problems = {}, [], []
        for field, places in found.items():
            start, end = places[0]
            if len(places) > 1:
                problems.append(f"'{field}' appears more than once; left as it is")
                continue
            if view[start] in b"{[":
                problems.append(f"'{field}' is not a single value (name the fields inside it); left as it is")
                continue
            instead = b"null"
            if view[start] == _QUOTE:
                start, end, instead = start + 1, end - 1, b""
            if view[start:end] == instead:
                continue  # blank already
            text = view[start:end].decode("utf-8")
            if len(text) > MAX_CHARACTERS or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text):
                problems.append(f"'{field}' is longer than {MAX_CHARACTERS} characters or holds control "
                                "characters; left as it is")
                continue
            taken[field] = text
            cuts.append((start, end, instead))
    except ValueError:  # _NotOneObject, a key that is not valid JSON, or not UTF-8
        return Blanked({}, set(), ["not one JSON object in UTF-8; left as it is"])
    if taken:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as copy:
            at = 0
            for start, end, instead in sorted(cuts):
                copy.write(memoryview(view)[at:start])
                copy.write(instead)
                at = end
            copy.write(memoryview(view)[at:])
    return Blanked(taken, set(found), problems)


def restored_sha256(path: str, taken: dict) -> str:
    """SHA-256 of the file at ``path`` once the characters that :func:`blank` took out are back."""
    view = _view(path)
    digest, at = hashlib.sha256(), 0
    for field, [(start, end)] in sorted(_find(view, list(taken)).items(), key=lambda item: item[1]):
        if view[start] == _QUOTE:
            start, end = start + 1, end - 1
        digest.update(memoryview(view)[at:start])
        digest.update(taken[field].encode("utf-8"))
        at = end
    digest.update(memoryview(view)[at:])
    return digest.hexdigest()


# --------------------------------------------------------------------------- finding the values
def _view(path: str):
    """The bytes of a file: mapped, not read, so a large file needs no memory of its own."""
    with open(path, "rb") as handle:
        try:
            return mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        except (ValueError, OSError):  # an empty file, or a mount that cannot map files
            return handle.read()


def _find(view, fields: list) -> dict:
    """``{field: [(start, end) of its value, ...]}`` for every field that the JSON object has."""
    wanted: dict = {}
    for field in fields:
        node = wanted
        for name in field.split("."):
            node = node.setdefault(name, {})
        node[None] = field
    found: dict = {}
    at = _after(_SPACE, view, len(codecs.BOM_UTF8) if view[:3] == codecs.BOM_UTF8 else 0)
    if view[at:at + 1] != b"{" or _after(_SPACE, view, _read_object(view, at, wanted, found)) != len(view):
        raise _NotOneObject
    return found


def _read_object(view, at: int, wanted: dict, found: dict) -> int:
    """Note where the wanted fields of the object at ``at`` are; returns the end of the object."""
    at = _after(_SPACE, view, at + 1)
    if view[at:at + 1] == b"}":
        return at + 1
    while True:
        end = _end_of_text(view, at)
        node = wanted.get(json.loads(view[at:end]), {})
        at = _after(_SPACE, view, end)
        if view[at:at + 1] != b":":
            raise _NotOneObject
        start = _after(_SPACE, view, at + 1)
        end = _read_object(view, start, node, found) if node and view[start:start + 1] == b"{" else _skip(view, start)
        if None in node:
            found.setdefault(node[None], []).append((start, end))
        at = _after(_SPACE, view, end)
        if view[at:at + 1] == b"}":
            return at + 1
        if view[at:at + 1] != b",":
            raise _NotOneObject
        at = _after(_SPACE, view, at + 1)


def _skip(view, at: int) -> int:
    """The end of the value at ``at``, without looking at what is in it."""
    if view[at:at + 1] == b'"':
        return _end_of_text(view, at)
    if view[at:at + 1] not in (b"{", b"["):
        return _after(_WORD, view, at)
    depth = 0
    while True:
        for token in _NESTED.finditer(view, at):
            if token.end() - token.start() > 1:  # a whole text
                continue
            character = view[token.start()]
            if character == _QUOTE:  # a text with escapes: read it on its own, then go on behind it
                at = _end_of_text(view, token.start())
                break
            depth += 1 if character in b"{[" else -1
            if depth == 0:
                return token.end()
        else:
            raise _NotOneObject


def _end_of_text(view, at: int) -> int:
    """The end of the text whose opening quote is at ``at``. Escapes are read one by one: a single
    pattern for the whole text would keep something in memory for each of them."""
    if view[at:at + 1] != b'"':
        raise _NotOneObject
    at = _PLAIN.match(view, at + 1).end()
    while view[at:at + 1] == b"\\":
        at = _PLAIN.match(view, at + 2).end()
    if view[at:at + 1] != b'"':
        raise _NotOneObject
    return at + 1


def _after(pattern, view, at: int) -> int:
    found = pattern.match(view, at)
    if found is None:
        raise _NotOneObject
    return found.end()
