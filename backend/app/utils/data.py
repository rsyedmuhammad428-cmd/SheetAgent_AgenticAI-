"""Shared helpers for tabular data: value coercion, CSV parsing, JSON-safe rows."""
from __future__ import annotations

import csv
import io
import logging
import math
import re
from datetime import date, datetime
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")


def coerce(val: Any) -> Any:
    """Turn numeric-looking strings ("1,250", "85", "3.5") into numbers."""
    if not isinstance(val, str):
        return val
    v = val.strip().replace(",", "")
    if not v:
        return val.strip()
    if v.lstrip("-").isdigit():
        try:
            return int(v)
        except ValueError:
            return val
    if _NUM_RE.match(v):
        try:
            return float(v)
        except ValueError:
            return val
    return val.strip()


def json_safe(value: Any) -> Any:
    """Convert numpy/pandas/datetime values to plain JSON-serialisable Python."""
    if value is None:
        return None
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    # numpy scalars / pandas Timestamp / NaT
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return json_safe(item())
        except (ValueError, TypeError):
            pass
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except (ValueError, TypeError):
            return None
    try:
        import pandas as pd  # local: pandas is heavy
        if pd.isna(value):
            return None
    except (ImportError, TypeError, ValueError):
        pass
    return str(value)


def clean_rows(rows: Iterable[dict]) -> list[dict]:
    """JSON-safe copies of rows with string keys."""
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append({str(k): json_safe(v) for k, v in r.items()})
    return out


def columns_of(rows: list[dict]) -> list[str]:
    """Union of keys across rows, in first-seen order."""
    seen: dict[str, None] = {}
    for r in rows:
        for k in r:
            seen.setdefault(k, None)
    return list(seen)


def parse_csv_text(text: str) -> list[dict]:
    """
    Parse comma-separated data pasted into a message, without an LLM.
    Non-CSV lines (instructions) are ignored. Returns [] if the text is not CSV.
    """
    csv_lines = []
    for line in text.strip().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("[") and "PREFERENCES" in stripped.upper():
            break
        if "," in stripped:
            csv_lines.append(stripped)

    if len(csv_lines) < 2:
        return []
    try:
        all_rows = list(csv.reader(io.StringIO("\n".join(csv_lines))))
    except csv.Error:
        return []

    header = [h.strip() for h in all_rows[0]]
    if len(header) < 2 or len(set(header)) != len(header) or not all(header):
        return []
    # A header row made only of numbers is data, not a header.
    if all(_NUM_RE.match(h.replace(",", "")) for h in header):
        return []

    data_rows = all_rows[1:]
    consistent = [r for r in data_rows if len(r) == len(header)]
    if len(consistent) < max(1, len(data_rows) * 0.5):
        return []

    result = [{col: coerce(row[i]) for i, col in enumerate(header)} for row in consistent]
    logger.info("Local CSV parse: %d rows x %d cols", len(result), len(header))
    return result
