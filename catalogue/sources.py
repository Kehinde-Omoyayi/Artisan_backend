"""The marketplace catalogue: world geography and the institution register.

This data used to be shipped inside the browser app. It belongs with the API:
the browser and the server both read it from here, so there is one copy and
one set of search rules.

Nothing in this module touches the `Locations` model or the institution table.
The published JSON files are the source of truth for the pickers and for the
validation the browser app performs on a saved profile.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
import re

from services.geography import (
    world_geography as _canonical_world_geography,
    canonical_location as _canonical_location,
    canonical_state as _canonical_state,
)

DATA = Path(__file__).resolve().parent / "data"
INSTITUTIONS = DATA / "institutions"

DEFAULTS = {
    "country": "Nigeria",
    "state": "Ogun",
    "area": "Abeokuta",
    "nearest_institution": "Federal University of Agriculture, Abeokuta",
    "nearest_institution_abbreviation": "FUNAAB",
}


# --------------------------------------------------------------------------
# World geography
# --------------------------------------------------------------------------


@lru_cache(maxsize=1)
def world_geography() -> dict:
    """The single canonical geography dataset used across the marketplace."""
    return _canonical_world_geography()


def _country_slug(country: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(country or "").strip().casefold()).strip("-")


def geography_index() -> dict:
    """Return the complete country/state index from the canonical dataset."""
    data = world_geography()
    return {
        "countries": {country: list(states.keys()) for country, states in data.items()},
        "files": {
            country: f"world-geography/{_country_slug(country)}.json"
            for country in data
        },
    }


def geography_version() -> str:
    """Content version for the shared geography file used by every API view."""
    path = Path(__file__).resolve().parent.parent / "services" / "data" / "world-geography.json"
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return ""


def country_areas(slug: str) -> dict:
    """Return the canonical state-to-area map for a country slug."""
    safe = str(slug or "").strip().casefold()
    if not safe or not re.fullmatch(r"[a-z0-9-]{1,80}", safe):
        return {}
    for country, states in world_geography().items():
        if _country_slug(country) == safe:
            return states
    return {}


def canonical_location(country, state, area):
    """Return canonical spelling for a valid country/state/locality triple."""
    return _canonical_location(country, state, area)


def canonical_state(country, state):
    """Return canonical spelling for a state in the global catalogue."""
    return _canonical_state(country, state)


# --------------------------------------------------------------------------
# Institution register
# --------------------------------------------------------------------------


@lru_cache(maxsize=1)
def index() -> dict:
    return json.loads((INSTITUTIONS / "index.json").read_text(encoding="utf-8"))


def _institution_sort_key(r):
    """Alphabetical by name; Nigeria always first when no country filter."""
    is_nigeria = 0 if r["country"].casefold() == "nigeria" else 1
    return (
        is_nigeria,
        r["name"].casefold(),
        r["country"].casefold(),
        r["state"].casefold(),
        r["area"].casefold(),
        r["source_id"],
    )


@lru_cache(maxsize=32)
def institutions(country):
    entry = next(
        (
            item
            for item in index()["countries"]
            if item["country"].casefold() == str(country).casefold()
        ),
        None,
    )
    rows = json.loads((INSTITUTIONS / entry["file"]).read_text(encoding="utf-8")) if entry else []
    return sorted(
        rows,
        key=lambda r: (
            r["name"].casefold(),
            r["state"].casefold(),
            r["area"].casefold(),
            r["source_id"],
        ),
    )


@lru_cache(maxsize=1)
def all_institutions():
    return tuple(
        sorted(
            (
                row
                for entry in index()["countries"]
                for row in institutions(entry["country"])
            ),
            key=_institution_sort_key,
        )
    )


@lru_cache(maxsize=1)
def source_records():
    return {row["source_id"]: row for row in all_institutions()}


@lru_cache(maxsize=1)
def _search_blobs():
    """One lower-cased haystack per institution, built once.

    Searching rebuilt the name/abbreviation/alias list for all 30k rows on every
    keystroke (~70 ms); matching against a prepared string is ~5 ms.
    """
    return {
        row["source_id"]: " ".join(
            [row["name"], *(row.get("abbreviations") or []), *(row.get("aliases") or [])]
        ).casefold()
        for row in all_institutions()
    }


def institution_record(source_id):
    return source_records().get(str(source_id or "").strip())


def catalogue_page(params):
    """Page the register: q / country / state / area / id, fifty rows at a time."""
    key = str(params.get("id") or "").strip()[:100]
    if key:
        row = institution_record(key)
        records = [row] if row else []
        return {
            "count": len(records),
            "results": [
                {
                    **row,
                    "id": row["source_id"],
                    "abbreviation": next(iter(row.get("abbreviations") or []), ""),
                    "campus": "",
                }
            ]
            if records
            else [],
            "offset": 0,
            "limit": 50,
            "source": "catalogue",
        }
    country = str(params.get("country") or "").strip()
    records = institutions(country) if country else all_institutions()
    for field in ("country", "state", "area"):
        value = str(params.get(field) or "").strip().casefold()[:150]
        if value:
            records = [r for r in records if r[field].casefold() == value]
    if country:
        records = sorted(
            records,
            key=lambda r: (
                r["name"].casefold(),
                r["state"].casefold(),
                r["area"].casefold(),
                r["source_id"],
            ),
        )
    elif not isinstance(records, tuple):
        records = sorted(records, key=_institution_sort_key)
    query = str(params.get("q") or "").strip().casefold()[:180]
    if query:
        blobs = _search_blobs()
        records = [r for r in records if query in blobs.get(r["source_id"], r["name"].casefold())]
    try:
        offset = max(0, min(int(params.get("offset") or 0), 1000000))
    except (TypeError, ValueError):
        offset = 0
    results = []
    for row in records[offset : offset + 50]:
        results.append(
            {
                **row,
                "id": row["source_id"],
                "abbreviation": next(iter(row.get("abbreviations") or []), ""),
                "campus": "",
            }
        )
    return {
        "count": len(records),
        "results": results,
        "offset": offset,
        "limit": 50,
        "source": "catalogue",
    }
