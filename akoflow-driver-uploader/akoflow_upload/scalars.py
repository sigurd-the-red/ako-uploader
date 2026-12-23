"""Typed JSON serialization for scalar values and small structured data.

Why not plain JSON?  JSON numbers have no declared type and many consumers (JavaScript,
jq, some Java/Go decoders) read every number as an IEEE-754 double, which is exact only
for integers in ``[-(2**53 - 1), 2**53 - 1]``.  A 64-bit counter such as
``9007199254740993`` silently becomes ``9007199254740992`` there.

The ``akoflow.values/v1`` document therefore stores every value as a node with an
explicit ``type``:

* integers inside the safe range are JSON numbers; outside it they are **decimal
  strings** (exact for any consumer), with ``type`` ``int64``, ``uint64`` or ``integer``
  (arbitrary precision) so a reader knows how to convert them back;
* ``float64`` values are written with Python's shortest round-trip representation, which
  every correctly rounding JSON parser maps back to the same double; ``NaN`` and the
  infinities, which JSON cannot express, are strings; ``exact_floats`` also adds the
  hexadecimal form (``float.hex``) for bit-exact archival;
* decimal literals that a double cannot represent exactly are kept as ``decimal`` strings
  instead of being rounded;
* ``bool``, ``string``, ``null``, ``bytes`` (base64), ``array`` and ``object`` nodes.

JSON is a text exchange format: it is the right representation for scalars, parameters
and metadata, not for large numerical arrays. Those stay in their native binary
scientific formats (HDF5, NetCDF, Zarr, Parquet, ``.npy``) and are uploaded as files.
"""
from __future__ import annotations

import base64
import decimal
import json
import math
import struct
from typing import Any

SCHEMA = "akoflow.values/v1"
SAFE_INT_MAX = 2**53 - 1
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1
UINT64_MAX = 2**64 - 1
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1

DECLARABLE_TYPES = {"int32", "int64", "uint64", "integer", "float32", "float64", "decimal",
                    "bool", "string", "null", "bytes"}


class ScalarError(ValueError):
    """Raised for values that cannot be serialized without losing information."""


def _int_node(value: int, declared: str | None = None) -> dict:
    kind = declared
    if kind is None:
        if INT64_MIN <= value <= INT64_MAX:
            kind = "int64"
        elif 0 <= value <= UINT64_MAX:
            kind = "uint64"
        else:
            kind = "integer"
    limits = {"int32": (INT32_MIN, INT32_MAX), "int64": (INT64_MIN, INT64_MAX), "uint64": (0, UINT64_MAX)}
    if kind in limits:
        low, high = limits[kind]
        if not low <= value <= high:
            raise ScalarError(f"{value} does not fit in {kind}")
    encoded: Any = value if -SAFE_INT_MAX <= value <= SAFE_INT_MAX else str(value)
    return {"type": kind, "value": encoded}


def _float_node(value: float, declared: str = "float64", exact: bool = False) -> dict:
    if declared == "float32":
        value = struct.unpack("<f", struct.pack("<f", value))[0]
    if math.isnan(value):
        encoded: Any = "NaN"
    elif math.isinf(value):
        encoded = "Infinity" if value > 0 else "-Infinity"
    else:
        encoded = value
    node = {"type": declared, "value": encoded}
    if exact and math.isfinite(value):
        node["hex"] = value.hex()
    return node


def encode(value: Any, *, exact_floats: bool = False) -> dict:
    """Encode a Python (or numpy) value as a typed node."""
    # explicit declaration: {"type": ..., "value": ...}
    if isinstance(value, dict) and set(value) <= {"type", "value", "unit", "description"} \
            and "type" in value and "value" in value and value["type"] in DECLARABLE_TYPES:
        node = _encode_declared(value["type"], value["value"], exact_floats)
        for extra in ("unit", "description"):
            if extra in value:
                node[extra] = value[extra]
        return node
    value = _from_numpy(value)
    if value is None:
        return {"type": "null", "value": None}
    if isinstance(value, bool):
        return {"type": "bool", "value": value}
    if isinstance(value, int):
        return _int_node(value)
    if isinstance(value, float):
        return _float_node(value, exact=exact_floats)
    if isinstance(value, decimal.Decimal):
        return _decimal_node(value, exact_floats)
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "bytes", "encoding": "base64", "value": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise ScalarError(f"object keys must be strings, got {key!r}")
        return {"type": "object", "fields": {k: encode(v, exact_floats=exact_floats) for k, v in value.items()}}
    if isinstance(value, (list, tuple)):
        return {"type": "array", "items": [encode(v, exact_floats=exact_floats) for v in value]}
    raise ScalarError(f"cannot serialize value of type {type(value).__name__}; "
                      "export it as a file in a scientific format instead")


def _encode_declared(kind: str, raw: Any, exact: bool) -> dict:
    try:
        if kind in ("int32", "int64", "uint64", "integer"):
            if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                raise ScalarError(f"{raw!r} is not an integer")
            return _int_node(int(raw), kind)
        if kind in ("float32", "float64"):
            if isinstance(raw, str):
                raw = {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf}.get(raw, raw)
            return _float_node(float(raw), kind, exact)
        if kind == "decimal":
            return {"type": "decimal", "value": str(decimal.Decimal(str(raw)))}
        if kind == "bool":
            if not isinstance(raw, bool):
                raise ScalarError(f"{raw!r} is not a boolean")
            return {"type": "bool", "value": raw}
        if kind == "string":
            return {"type": "string", "value": str(raw)}
        if kind == "null":
            return {"type": "null", "value": None}
        if kind == "bytes":
            base64.b64decode(raw, validate=True)
            return {"type": "bytes", "encoding": "base64", "value": raw}
    except (TypeError, decimal.InvalidOperation, ArithmeticError, ValueError) as exc:
        raise ScalarError(f"value {raw!r} is not a valid {kind}: {exc}") from exc
    raise ScalarError(f"unsupported declared type {kind}")  # pragma: no cover


def _decimal_node(value: decimal.Decimal, exact: bool) -> dict:
    """A decimal literal parsed from JSON: keep it as float64 only if that is lossless."""
    if value == value.to_integral_value() and "E" not in str(value).upper() and "." not in str(value):
        return _int_node(int(value))
    as_float = float(value)
    if math.isfinite(as_float) and decimal.Decimal(repr(as_float)) == value:
        return _float_node(as_float, exact=exact)
    return {"type": "decimal", "value": str(value)}


def _from_numpy(value: Any) -> Any:
    module = type(value).__module__
    if module != "numpy":
        return value
    import numpy as np  # only reached when numpy values were given

    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.ndarray):
        if value.size > 10_000:
            raise ScalarError("large arrays must be exported in a native binary format, not JSON")
        return value.tolist()
    return value


def decode(node: Any) -> Any:
    """Inverse of :func:`encode` (``float32`` decodes to a Python float)."""
    if not isinstance(node, dict) or "type" not in node:
        raise ScalarError(f"not a typed value node: {node!r}")
    kind = node["type"]
    if kind == "null":
        return None
    if kind == "bool":
        return bool(node["value"])
    if kind in ("int32", "int64", "uint64", "integer"):
        return int(node["value"])
    if kind in ("float32", "float64"):
        if "hex" in node:
            return float.fromhex(node["hex"])
        raw = node["value"]
        return float({"NaN": "nan", "Infinity": "inf", "-Infinity": "-inf"}.get(raw, raw)) \
            if isinstance(raw, str) else float(raw)
    if kind == "decimal":
        return decimal.Decimal(node["value"])
    if kind == "string":
        return node["value"]
    if kind == "bytes":
        return base64.b64decode(node["value"])
    if kind == "array":
        return [decode(x) for x in node["items"]]
    if kind == "object":
        return {k: decode(v) for k, v in node["fields"].items()}
    raise ScalarError(f"unknown value type {kind!r}")


def load_json_exact(text: str) -> Any:
    """Parse JSON keeping integers exact and decimal literals as ``Decimal`` so that
    nothing is rounded before :func:`encode` decides how to represent it."""
    return json.loads(text, parse_float=decimal.Decimal,
                      parse_constant=lambda c: {"NaN": math.nan, "Infinity": math.inf,
                                                "-Infinity": -math.inf}[c])


def build_document(values: dict, *, sources: list, exact_floats: bool = False) -> dict:
    return {
        "schema": SCHEMA,
        "sources": sources,
        "values": {name: encode(v, exact_floats=exact_floats) for name, v in values.items()},
    }


def dumps(document: dict) -> str:
    # allow_nan=False: non-finite floats were already turned into strings; anything else
    # reaching the encoder would produce invalid JSON.
    return json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
