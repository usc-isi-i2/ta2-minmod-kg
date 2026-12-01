"""Known wrong values in single records of the site JSON, and their corrections.

The list is a CSV in the data repository (``data/corrections/site.csv``) with
the columns ``source_id, record_id, field, old_value, new_value, note``. A row
matches a record when ``source_id`` and ``record_id`` equal the record's, and
the record still has ``old_value``:

- ``location``: ``location_info.location`` (WKT) equals ``old_value``; it is
  replaced by ``new_value``.
- ``state_or_province``: a state candidate's ``normalized_uri`` equals
  ``old_value``; those candidates are removed, and when ``new_value`` is set a
  candidate with that URI takes their place.

All comparisons are exact. A row whose ``old_value`` the record no longer has
(the source was fixed, or the value changed since) does nothing, so a newer
value is never overwritten.

The ETL merge applies the list to each raw site before the site is normalized,
like the commodity corrections. Sites created or edited through the API are
not corrected.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

import shapely.wkt

COLUMNS = ["source_id", "record_id", "field", "old_value", "new_value", "note"]
FIELDS = ("location", "state_or_province")
MR = "https://minmod.isi.edu/resource/"
SOURCE = "MinMod site corrections"


@dataclass(frozen=True)
class SiteCorrection:
    source_id: str
    record_id: str
    field: Literal["location", "state_or_province"]
    old_value: str
    new_value: Optional[str]
    note: str


class SiteCorrections:
    def __init__(self, rows: list[SiteCorrection]):
        self.rows = rows
        self.index: dict[tuple[str, str], list[SiteCorrection]] = {}
        seen = set()
        for row in rows:
            key = (row.source_id, row.record_id, row.field, row.old_value)
            if key in seen:
                raise ValueError(f"Duplicated site correction: {row}")
            seen.add(key)
            self.index.setdefault((row.source_id, row.record_id), []).append(row)

    @staticmethod
    def from_file(path: Optional[Path]) -> SiteCorrections:
        """Read the list; a missing file is an empty list."""
        if path is None or not path.exists():
            return SiteCorrections([])
        return read(str(path), path.stat().st_mtime_ns)

    def apply(self, site: dict) -> list[SiteCorrection]:
        """Correct the site in place; returns the rows that applied."""
        rows = self.index.get((site.get("source_id"), site.get("record_id")))
        location_info = site.get("location_info")
        if not rows or not location_info:
            return []
        applied = []
        for row in rows:
            if row.field == "location":
                if location_info.get("location") == row.old_value:
                    location_info["location"] = row.new_value
                    applied.append(row)
                continue
            states = location_info.get("state_or_province") or []
            keep = [s for s in states if s.get("normalized_uri") != row.old_value]
            if len(keep) == len(states):
                continue
            if row.new_value is not None:
                keep.insert(
                    0,
                    {
                        "source": SOURCE,
                        "confidence": 1.0,
                        "normalized_uri": row.new_value,
                    },
                )
            location_info["state_or_province"] = keep
            applied.append(row)
        return applied


@lru_cache(maxsize=4)
def read(path: str, mtime_ns: int) -> SiteCorrections:
    # once per process and file version
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != COLUMNS:
            raise ValueError(f"{path}: expected the columns {COLUMNS}")
        rows = []
        for i, raw in enumerate(reader, start=2):
            r = {k: (v or "").strip() for k, v in raw.items()}
            if r["source_id"] == "" or r["record_id"] == "" or r["old_value"] == "":
                raise ValueError(
                    f"{path}:{i}: source_id, record_id and old_value are required"
                )
            if r["field"] not in FIELDS:
                raise ValueError(f"{path}:{i}: field must be one of {FIELDS}")
            if r["field"] == "location":
                if r["new_value"] == "":
                    raise ValueError(f"{path}:{i}: a location needs a new_value")
                for value in (r["old_value"], r["new_value"]):
                    try:
                        shapely.wkt.loads(value)
                    except Exception as e:
                        raise ValueError(f"{path}:{i}: not WKT: {value}") from e
            else:
                for value in (r["old_value"], r["new_value"]):
                    if value != "" and not value.startswith(MR):
                        raise ValueError(f"{path}:{i}: not a MinMod resource: {value}")
            rows.append(
                SiteCorrection(
                    source_id=r["source_id"],
                    record_id=r["record_id"],
                    field=r["field"],  # type: ignore
                    old_value=r["old_value"],
                    new_value=r["new_value"] or None,
                    note=r["note"],
                )
            )
    return SiteCorrections(rows)
