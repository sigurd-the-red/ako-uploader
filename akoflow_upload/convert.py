"""Optional, explicit data representations derived from selected files.

Nothing here modifies an original file. Every conversion writes a *derived* file into
the staging area; the manifest records the original path and SHA-256 next to the derived
one, so the transformation is traceable. Whether the original is uploaded too is decided
by ``serialization.preserve_original_files`` (default ``true``).

Implemented:

* ``tables: csv-schema`` – a Frictionless Data *Tabular Data Resource* descriptor
  (``<file>.resource.json``) with inferred column types, units and missing-value
  conventions, written next to each CSV/TSV;
* column selection for CSV/TSV (``columns``) producing a derived CSV;
* ``tables: parquet`` – CSV/TSV to Apache Parquet. Requires ``pyarrow``; types come from
  the same inference, integers that do not fit int64 are refused rather than rounded.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as _dt
import io
import json
import os
import re
from typing import Iterable, Optional

from .errors import PreparationError, UsageError

TABLE_EXTENSIONS = {".csv": ",", ".tsv": "\t"}
DEFAULT_MISSING = ["", "NA", "N/A", "NaN", "null"]

_INT_RE = re.compile(r"^[+-]?\d+$")
_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$|^[+-]?(inf|infinity|nan)$", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_BOOL_VALUES = {"true": True, "false": False, "True": True, "False": False, "TRUE": True, "FALSE": False}

# type lattice: a column starts as the most specific type and widens as values arrive
_ORDER = ["boolean", "integer", "number", "date", "datetime", "string"]


def is_table(relpath: str) -> bool:
    return os.path.splitext(relpath)[1].lower() in TABLE_EXTENSIONS


def _delimiter(path: str) -> str:
    return TABLE_EXTENSIONS.get(os.path.splitext(path)[1].lower(), ",")


def _value_type(text: str) -> str:
    if text in _BOOL_VALUES:
        return "boolean"
    if _INT_RE.match(text):
        return "integer"
    if _NUM_RE.match(text):
        return "number"
    if _DATE_RE.match(text):
        try:
            _dt.date.fromisoformat(text)
            return "date"
        except ValueError:
            return "string"
    if _DATETIME_RE.match(text):
        return "datetime"
    return "string"


def _widen(current: Optional[str], new: str) -> str:
    if current is None:
        return new
    if current == new:
        return current
    pair = {current, new}
    if pair <= {"integer", "number"}:
        return "number"
    if pair <= {"date", "datetime"}:
        return "datetime"
    return "string"


@dataclasses.dataclass
class TableProfile:
    fields: list          # [{"name", "type", ...}]
    rows: int
    delimiter: str
    integer_bounds: dict  # column -> (min, max) for integer columns


def profile_table(path: str, missing_values: Iterable[str]) -> TableProfile:
    """Single streaming pass over a CSV/TSV inferring a type for each column."""
    missing = set(missing_values)
    delimiter = _delimiter(path)
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            try:
                header = next(reader)
            except StopIteration:
                raise PreparationError(f"{path}: empty table (no header row)") from None
            if len(set(header)) != len(header):
                raise PreparationError(f"{path}: duplicate column names in header")
            types: list = [None] * len(header)
            missing_counts = [0] * len(header)
            bounds: dict = {}
            rows = 0
            for line_no, row in enumerate(reader, start=2):
                if not row:
                    continue
                if len(row) != len(header):
                    raise PreparationError(
                        f"{path}: line {line_no} has {len(row)} fields, header has {len(header)}")
                rows += 1
                for i, cell in enumerate(row):
                    if cell in missing:
                        missing_counts[i] += 1
                        continue
                    kind = _value_type(cell.strip())
                    types[i] = _widen(types[i], kind)
                    if kind == "integer" and types[i] == "integer":
                        v = int(cell)
                        lo, hi = bounds.get(i, (v, v))
                        bounds[i] = (min(lo, v), max(hi, v))
    except UnicodeDecodeError as exc:
        raise PreparationError(f"{path}: not UTF-8 text ({exc})") from exc
    except csv.Error as exc:
        raise PreparationError(f"{path}: malformed CSV ({exc})") from exc
    fields = []
    for i, name in enumerate(header):
        field = {"name": name, "type": types[i] or "any"}
        if missing_counts[i]:
            field["akoflow:missingCount"] = missing_counts[i]
        fields.append(field)
    return TableProfile(fields, rows, delimiter,
                        {header[i]: b for i, b in bounds.items() if types[i] == "integer"})


def table_resource(path: str, relpath: str, sha256: str, size: int, *, units: dict,
                   missing_values: list, descriptions: Optional[dict] = None,
                   path_override: Optional[str] = None) -> dict:
    """``path_override``: absolute URL of the table when it is not stored next to the descriptor
    (e.g. reused through AkôHub)."""
    """Frictionless Data *Tabular Data Resource* descriptor for one CSV/TSV file."""
    prof = profile_table(path, missing_values)
    unknown_units = set(units) - {f["name"] for f in prof.fields}
    if unknown_units:
        raise UsageError(f"{relpath}: units given for unknown columns: {sorted(unknown_units)}")
    for field in prof.fields:
        if field["name"] in units:
            # Frictionless allows custom field properties; 'unit' is not standardised there.
            field["unit"] = units[field["name"]]
        if descriptions and field["name"] in descriptions:
            field["description"] = descriptions[field["name"]]
    name = re.sub(r"[^a-z0-9._-]+", "-", os.path.basename(relpath).lower()).strip("-") or "table"
    return {
        "profile": "tabular-data-resource",
        "name": name,
        "path": path_override or os.path.basename(relpath),
        "format": os.path.splitext(relpath)[1].lstrip(".").lower(),
        "mediatype": "text/csv" if prof.delimiter == "," else "text/tab-separated-values",
        "encoding": "utf-8",
        "bytes": size,
        "hash": f"sha256:{sha256}",
        "dialect": {"delimiter": prof.delimiter, "header": True},
        "schema": {"fields": prof.fields, "missingValues": list(missing_values)},
        "akoflow:rows": prof.rows,
    }


def select_columns(src: str, dst: str, columns: list) -> dict:
    """Write a derived CSV with only ``columns`` (in the given order)."""
    delimiter = _delimiter(src)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(src, newline="", encoding="utf-8") as handle, \
            open(dst, "w", newline="", encoding="utf-8") as out:
        reader = csv.reader(handle, delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration:
            raise PreparationError(f"{src}: empty table (no header row)") from None
        missing = [c for c in columns if c not in header]
        if missing:
            raise PreparationError(f"{src}: columns not found: {missing} (available: {header})")
        index = [header.index(c) for c in columns]
        writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
        writer.writerow(columns)
        rows = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise PreparationError(f"{src}: row {rows + 2} has {len(row)} fields, header has {len(header)}")
            writer.writerow([row[i] for i in index])
            rows += 1
    return {"operation": "select-columns", "columns": columns, "rows": rows}


def parquet_available() -> bool:
    try:
        import pyarrow  # noqa: F401  type: ignore
        import pyarrow.parquet  # noqa: F401  type: ignore
        return True
    except ImportError:
        return False


def csv_to_parquet(src: str, dst: str, missing_values: list, compression: str = "zstd") -> dict:
    """Convert CSV/TSV to Parquet with explicit, inferred column types."""
    if not parquet_available():
        raise UsageError("Parquet conversion needs pyarrow (pip install pyarrow)")
    import pyarrow as pa  # type: ignore
    import pyarrow.csv as pacsv  # type: ignore
    import pyarrow.parquet as pq  # type: ignore

    prof = profile_table(src, missing_values)
    arrow_types = {"boolean": pa.bool_(), "integer": pa.int64(), "number": pa.float64(),
                   "date": pa.date32(), "datetime": pa.timestamp("us"), "string": pa.string(),
                   "any": pa.string()}
    for name, (lo, hi) in prof.integer_bounds.items():
        if lo < -(2**63) or hi > 2**63 - 1:
            raise PreparationError(f"{src}: column '{name}' has integers outside int64; "
                                   "keep the CSV or declare it as string")
    column_types = {f["name"]: arrow_types[f["type"]] for f in prof.fields}
    try:
        table = _read_typed(pacsv, src, prof, column_types, missing_values)
    except pa.ArrowException as exc:
        raise PreparationError(f"{src}: Parquet conversion failed ({exc}); keep tables: original "
                               "or csv-schema for this file") from exc
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    pq.write_table(table, dst, compression=compression)
    return {"operation": "csv-to-parquet", "rows": table.num_rows, "parquet_compression": compression,
            "pyarrow_version": pa.__version__,
            "schema": [{"name": f["name"], "type": str(column_types[f["name"]])} for f in prof.fields]}


def _read_typed(pacsv, src, prof, column_types, missing_values):
    return pacsv.read_csv(
        src,
        parse_options=pacsv.ParseOptions(delimiter=prof.delimiter),
        convert_options=pacsv.ConvertOptions(column_types=column_types, null_values=list(missing_values),
                                             strings_can_be_null=True,
                                             true_values=["true", "True", "TRUE"],
                                             false_values=["false", "False", "FALSE"]))


def dump_resource(resource: dict) -> str:
    buffer = io.StringIO()
    json.dump(resource, buffer, indent=2, ensure_ascii=False)
    return buffer.getvalue() + "\n"
