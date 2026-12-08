"""One loader per source file. Every loader returns the same columns (``COLUMNS``).

    uid            <source>:<source_id>, e.g. v3:ATO-01, frm_family:F-01, graph:structuring
    source         short source name (see SOURCES)
    source_id      the id inside that source
    parent_id      v3 ``Parent ID`` only, '' elsewhere
    name           pattern name
    text           "Name: … | Definition: … | Signals: …", empty parts dropped
    orig_category  the category the source itself gives
    family         v3 ``Fraud family`` only, '' elsewhere
    category_label v3 ``Category`` only (108 values), '' elsewhere: the label the
                   classifier learns from and places other rows into

Excel header rows are found by searching the first rows for the expected column
names, so a header on row 1, 3 or 4 is all handled the same way.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd

from patternlab.pattern_index import sources as src
from patternlab.pattern_index.text import build_text, clean, strip_html, strip_markdown

log = logging.getLogger(__name__)

COLUMNS = [
    "uid",
    "source",
    "source_id",
    "parent_id",
    "name",
    "text",
    "orig_category",
    "family",
    "category_label",
]

V3 = "v3"
FRM_FAMILY = "frm_family"
FRM_RULE = "frm_rule"
GRAPH = "graph"
SEED = "seed"
SCENARIO = "scenario"
EXTENSIVE = "extensive"

_HEADER_SCAN_ROWS = 15


# --------------------------------------------------------------------------- helpers


def _norm(value: Any) -> str:
    return clean(value).lower()


def _record(
    source: str,
    source_id: str,
    name: str,
    text: str,
    orig_category: str,
    parent_id: str = "",
    family: str = "",
    category_label: str = "",
) -> dict[str, str]:
    return {
        "uid": f"{source}:{source_id}",
        "source": source,
        "source_id": source_id,
        "parent_id": parent_id,
        "name": name,
        "text": text,
        "orig_category": orig_category,
        "family": family,
        "category_label": category_label,
    }


def _frame(records: list[dict[str, str]]) -> pd.DataFrame:
    return pd.DataFrame.from_records(records, columns=COLUMNS)


def _match_sheet(available: list[str], wanted: str, path: Path) -> str:
    """Exact name, else case-insensitive, else same name without a '(N)' count suffix."""
    if wanted in available:
        return wanted
    by_norm = {_norm(s): s for s in available}
    if _norm(wanted) in by_norm:
        return by_norm[_norm(wanted)]
    stem = _norm(wanted.split("(")[0])
    for name in available:
        if _norm(name.split("(")[0]) == stem:
            log.warning("%s: using sheet %r for %r", path.name, name, wanted)
            return name
    raise KeyError(f"{path.name}: sheet {wanted!r} not found. Sheets: {available}")


def _unique_headers(cells: list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, cell in enumerate(cells):
        name = clean(cell) or f"_col{i}"
        if name in seen:
            seen[name] += 1
            name = f"{name}.{seen[name]}"
        else:
            seen[name] = 0
        out.append(name)
    return out


def read_sheet(path: Path, sheet: str, header_contains: list[str]) -> pd.DataFrame:
    """Read a sheet, using the first row (within the top rows) that holds ``header_contains``."""
    with pd.ExcelFile(path) as xls:
        sheet_name = _match_sheet(list(xls.sheet_names), sheet, path)
        raw = xls.parse(sheet_name, header=None, dtype=object)

    wanted = {_norm(c) for c in header_contains}
    for i in range(min(_HEADER_SCAN_ROWS, len(raw))):
        cells = {_norm(v) for v in raw.iloc[i].tolist()}
        if wanted <= cells:
            body = raw.iloc[i + 1 :].copy()
            body.columns = _unique_headers(raw.iloc[i].tolist())
            log.debug("%s / %s: header on row %d", path.name, sheet_name, i + 1)
            return body.reset_index(drop=True)

    preview = raw.head(_HEADER_SCAN_ROWS).to_string(max_colwidth=25)
    raise ValueError(
        f"{path.name} / {sheet_name}: no header row with {header_contains} "
        f"in the first {_HEADER_SCAN_ROWS} rows:\n{preview}"
    )


def _columns(df: pd.DataFrame, names: list[str], where: str) -> dict[str, str]:
    """Map the column names we use to the sheet's actual column names (case/space-insensitive)."""
    lookup = {_norm(c): c for c in df.columns}
    missing = [n for n in names if _norm(n) not in lookup]
    if missing:
        raise KeyError(
            f"{where}: missing columns {missing}. Columns: {list(df.columns)}"
        )
    return {n: lookup[_norm(n)] for n in names}


def _rows(df: pd.DataFrame, names: list[str], where: str) -> list[dict[str, Any]]:
    """Records keyed by our column names instead of the sheet's spelling."""
    cols = _columns(df, names, where)
    return [
        {n: row[actual] for n, actual in cols.items()} for row in df.to_dict("records")
    ]


# --------------------------------------------------------------------------- loaders


def load_v3(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.V3_FILE
    df = read_sheet(path, "All patterns", ["ID", "Pattern"])
    names = [
        "ID",
        "Pattern",
        "Parent ID",
        "What changes vs parent",
        "Definition",
        "Signals",
        "Fraud family",
        "Category",
    ]
    records = []
    for r in _rows(df, names, f"{path.name} / All patterns"):
        source_id = clean(r["ID"])
        if not source_id:
            continue
        name = clean(r["Pattern"])
        family = clean(r["Fraud family"])
        category = clean(r["Category"])
        text = build_text(
            [
                ("Name", name),
                ("Variant", r["What changes vs parent"]),
                ("Definition", r["Definition"]),
                ("Signals", r["Signals"]),
            ]
        )
        records.append(
            _record(
                V3,
                source_id,
                name,
                text,
                orig_category=" / ".join(p for p in (family, category) if p),
                parent_id=clean(r["Parent ID"]),
                family=family,
                category_label=category,
            )
        )
    return _frame(records)


def load_frm_families(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.FRM_FILE
    sheet = "Library Families (37)"
    df = read_sheet(path, sheet, ["ID", "Family"])
    names = ["ID", "Family", "Fraud type", "Entities", "Mechanism", "Theme"]
    records = []
    for r in _rows(df, names, f"{path.name} / {sheet}"):
        source_id = clean(r["ID"])
        if not source_id:
            continue
        name = clean(r["Family"])
        text = build_text(
            [
                ("Name", name),
                ("Fraud type", r["Fraud type"]),
                ("Entities", r["Entities"]),
                ("Definition", r["Mechanism"]),
            ]
        )
        records.append(_record(FRM_FAMILY, source_id, name, text, clean(r["Theme"])))
    return _frame(records)


def load_frm_rules(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.FRM_FILE
    sheet = "Live Rules (18)"
    df = read_sheet(path, sheet, ["Rule key", "Title"])
    names = ["Rule key", "Title", "What it detects", "Pattern theme"]
    records = []
    for r in _rows(df, names, f"{path.name} / {sheet}"):
        source_id = clean(r["Rule key"])
        if not source_id:
            continue
        name = clean(r["Title"])
        text = build_text([("Name", name), ("Definition", r["What it detects"])])
        records.append(
            _record(FRM_RULE, source_id, name, text, clean(r["Pattern theme"]))
        )
    return _frame(records)


def load_graph_schemas(input_dir: Path) -> pd.DataFrame:
    records = []
    for path in sorted(input_dir.glob(f"*{src.GRAPH_SCHEMA_SUFFIX}")):
        data = json.loads(path.read_text(encoding="utf-8"))
        chars = data.get("pattern_characteristics") if isinstance(data, dict) else None
        if not isinstance(chars, dict):
            keys = list(data) if isinstance(data, dict) else type(data).__name__
            raise KeyError(
                f"{path.name}: no 'pattern_characteristics' object (top level: {keys})"
            )
        source_id = path.name.removesuffix(src.GRAPH_SCHEMA_SUFFIX)
        fraud_type = clean(chars.get("fraud_type"))
        name = fraud_type or source_id
        text = build_text(
            [
                ("Name", name),
                ("Definition", chars.get("description")),
                ("Signals", chars.get("key_indicators")),
                ("Typical pattern", chars.get("typical_pattern")),
            ]
        )
        records.append(_record(GRAPH, source_id, name, text, fraud_type))
    return _frame(records)


def _parse_tag(tag: Any) -> str:
    """``"['LOAN-FRD-101']"`` / ``['LOAN-FRD-101']`` / ``'LOAN-FRD-101'`` -> ``LOAN-FRD-101``."""
    if isinstance(tag, str) and tag.strip().startswith("["):
        try:
            tag = ast.literal_eval(tag.strip())
        except (ValueError, SyntaxError):
            tag = tag.strip().strip("[]")
    if isinstance(tag, (list, tuple)):
        tag = tag[0] if tag else ""
    return clean(tag).strip("'\" ")


def load_seeds(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.SEEDS_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise TypeError(f"{path.name}: expected a JSON list, got {type(data).__name__}")
    records = []
    for i, obj in enumerate(data):
        name = clean(obj.get("pattern_name"))
        source_id = _parse_tag(obj.get("tag"))
        if not source_id:
            source_id = f"row-{i:03d}"
            log.warning(
                "%s: item %d (%r) has no tag; using %s", path.name, i, name, source_id
            )
        belongs_to = clean(obj.get("belongs_to"))
        text = build_text(
            [
                ("Name", name),
                ("Definition", obj.get("remark")),
                ("Insights", strip_html(obj.get("insights"))),
                ("Belongs to", belongs_to),
            ]
        )
        records.append(_record(SEED, source_id, name, text, belongs_to))
    return _frame(records)


_SCENARIO_ROW_RE = re.compile(r"^\|\s*[*_`]*F0")
_SCENARIO_ID_RE = re.compile(r"F\d{3}")
_H2_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
_SECTION_NUMBER_RE = re.compile(r"^(\d+)\.")

# "## 11. Suggested first implementation batch" re-lists F0xx ids in status tables
# (11.1-11.3); only the catalogue sections define scenarios.
_SCENARIO_SKIP_SECTIONS = {"11"}


def load_scenarios(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.SCENARIOS_FILE
    heading = ""
    skipping = False
    records = []
    for lineno, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        stripped = line.strip()
        h2 = _H2_RE.match(stripped)
        if h2:
            heading = strip_markdown(h2.group(1))
            number = _SECTION_NUMBER_RE.match(heading)
            skipping = bool(number) and number.group(1) in _SCENARIO_SKIP_SECTIONS
            continue
        if skipping or not _SCENARIO_ROW_RE.match(stripped):
            continue
        cells = [c.strip() for c in _CELL_SPLIT_RE.split(stripped.strip("|"))]
        found = _SCENARIO_ID_RE.search(cells[0])
        if not found or len(cells) < 2:
            log.warning(
                "%s:%d: skipping unparsable row %r", path.name, lineno, stripped[:80]
            )
            continue
        name = strip_markdown(cells[1])
        detail = strip_markdown(cells[2]) if len(cells) > 2 else ""
        text = build_text([("Name", name), ("Definition", detail)])
        records.append(_record(SCENARIO, found.group(0), name, text, heading))
    return _frame(records)


def load_extensive(input_dir: Path) -> pd.DataFrame:
    path = input_dir / src.EXTENSIVE_FILE
    sheet = "Pattern Catalogue"
    df = read_sheet(path, sheet, ["Pattern ID", "Known pattern"])
    names = [
        "Pattern ID",
        "Known pattern",
        "Fraud type",
        "Ordered event sequence",
        "Mandatory signals",
        "Domain",
    ]
    records = []
    for r in _rows(df, names, f"{path.name} / {sheet}"):
        source_id = clean(r["Pattern ID"])
        if not source_id:
            continue
        name = clean(r["Known pattern"])
        text = build_text(
            [
                ("Name", name),
                ("Fraud type", r["Fraud type"]),
                ("Sequence", r["Ordered event sequence"]),
                ("Signals", r["Mandatory signals"]),
            ]
        )
        records.append(_record(EXTENSIVE, source_id, name, text, clean(r["Domain"])))
    return _frame(records)


LOADERS: dict[str, Callable[[Path], pd.DataFrame]] = {
    V3: load_v3,
    FRM_FAMILY: load_frm_families,
    FRM_RULE: load_frm_rules,
    GRAPH: load_graph_schemas,
    SEED: load_seeds,
    SCENARIO: load_scenarios,
    EXTENSIVE: load_extensive,
}


def load_all(input_dir: str | Path, all_sources: bool = False) -> pd.DataFrame:
    """Load the v3 catalogue, or with ``all_sources`` every source, concatenated (Step 2.1)."""
    input_dir = Path(input_dir)
    selected = LOADERS if all_sources else {V3: LOADERS[V3]}
    frames = []
    for source, loader in selected.items():
        frame = loader(input_dir)
        log.info("Loaded %-11s %5d rows", source, len(frame))
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)[COLUMNS]
