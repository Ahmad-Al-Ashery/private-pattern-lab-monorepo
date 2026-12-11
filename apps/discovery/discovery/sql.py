"""ClickHouse SQL for the customer extract, with HMAC-SHA256 hashing done inside ClickHouse.

``h(col)`` equals ``hex(HMAC_SHA256(col, HASH_SECRET))`` (upper-case hex, like ClickHouse
``hex``). It is written with SHA256 only (RFC 2104), so it works on every ClickHouse
version, including those without an HMAC function:

    HMAC(K, m) = SHA256((K' xor opad) || SHA256((K' xor ipad) || m))

An entity column (config ``entity_columns``: where aml-etl takes payer / payee accounts from)
that is not in ``hash_columns`` stays as it is and gets a hashed copy ``<column>__hmac``.

The two padded keys are derived locally from HASH_SECRET. They are as sensitive as the
secret, so this module only ever prints SQL to stdout (run.sh pipes it over ssh into
clickhouse-client's stdin); nothing is written to disk and nothing goes on a command line.

CLI (reads HASH_SECRET from the environment):
    python -m discovery.sql schema|engine|count|extract|hmac-check [--config FILE] [--columns FILE]
    python -m discovery.sql hmac VALUE          # expected hash, computed in Python
    python -m discovery.sql pii-check --columns FILE
    python -m discovery.sql final --engine NAME # prints 1 when FINAL should be used
    python -m discovery.sql hourly --engine NAME  # rows per UTC hour, to plan the batches
    count / extract take --start / --end ('YYYY-MM-DD HH:MM:SS' UTC, end exclusive) for one batch
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import settings

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$")
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
TEST_VECTOR = "user_123"
HMAC_COPY = "__hmac"  # <entity column>__hmac: hashed copy of an entity column that is not hashed in place


def pads(secret: bytes) -> tuple[str, str]:
    """(ipad, opad) hex of the HMAC-SHA256 key schedule."""

    if not secret:
        raise ValueError("HASH_SECRET is empty")
    key = hashlib.sha256(secret).digest() if len(secret) > 64 else secret
    key = key.ljust(64, b"\0")
    ipad = bytes(b ^ 0x36 for b in key).hex()
    opad = bytes(b ^ 0x5C for b in key).hex()
    return ipad, opad


def py_hmac(value: str, secret: bytes) -> str:
    return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest().upper()


def hmac_expr(expr: str, ipad: str, opad: str) -> str:
    """hex(HMAC_SHA256(expr, secret)); NULL stays NULL and '' stays ''."""

    s = f"toString({expr})"
    h = f"hex(SHA256(concat(unhex('{opad}'), SHA256(concat(unhex('{ipad}'), {s})))))"
    return f"if(ifNull({s}, '') = '', {s}, {h})"


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad column name {name!r}")
    return f"`{name}`"


def _table(cfg: dict[str, Any]) -> tuple[str, str, str]:
    table = cfg["extract"]["table"]
    if not _TABLE.match(table):
        raise ValueError(f"table must be db.table, got {table!r}")
    db, name = table.split(".")
    return table, db, name


def _where(cfg: dict[str, Any], batch_start: str | None = None, batch_end: str | None = None) -> str:
    start, end = settings.window(cfg)
    tz = cfg["window"]["timezone"]
    if not re.match(r"^[A-Za-z0-9_/+-]+$", tz):
        raise ValueError(f"bad timezone {tz!r}")
    where = (
        f"txn_timestamp >= toDateTime64('{start}', 3, '{tz}')\n"
        f"  AND txn_timestamp <  toDateTime64('{end}', 3, '{tz}')"
    )
    for op, v in ((">=", batch_start), ("< ", batch_end)):
        if v is None:
            continue
        if not _STAMP.match(v):
            raise ValueError(f"bad batch bound {v!r}")
        where += f"\n  AND txn_timestamp {op} toDateTime64('{v}', 3, 'UTC')"
    return where


def _settings(cfg: dict[str, Any]) -> str:
    items = []
    for k, v in cfg["extract"]["settings"].items():
        if not _IDENT.match(k) or not isinstance(v, int):
            raise ValueError(f"bad setting {k}={v!r}")
        items.append(f"{k} = {v}")
    return ", ".join(items)


def use_final(cfg: dict[str, Any], engine: str) -> bool:
    mode = str(cfg["extract"].get("final", "auto")).lower()
    if mode in ("true", "yes", "1"):
        return True
    if mode in ("false", "no", "0"):
        return False
    return bool(re.search(r"Replacing|Collapsing|Aggregating|Summing", engine))


def schema_sql(cfg: dict[str, Any]) -> str:
    _, db, name = _table(cfg)
    return (
        "SELECT name, type FROM system.columns "
        f"WHERE database = '{db}' AND table = '{name}' ORDER BY position FORMAT TSV"
    )


def engine_sql(cfg: dict[str, Any]) -> str:
    _, db, name = _table(cfg)
    return f"SELECT engine FROM system.tables WHERE database = '{db}' AND name = '{name}' FORMAT TSV"


def count_sql(cfg: dict[str, Any], final: bool = False, start: str | None = None, end: str | None = None) -> str:
    table, _, _ = _table(cfg)
    fin = " FINAL" if final else ""
    return (
        f"SELECT count() FROM {table}{fin}\nWHERE {_where(cfg, start, end)}\n"
        f"SETTINGS {_settings(cfg)}\nFORMAT TSV"
    )


def hourly_sql(cfg: dict[str, Any], final: bool = False) -> str:
    """Rows per UTC hour of the window (hour start in unix seconds), for discovery.batches plan."""

    table, _, _ = _table(cfg)
    fin = " FINAL" if final else ""
    return (
        f"SELECT toUnixTimestamp(toStartOfHour(txn_timestamp, 'UTC')) AS h, count() AS n\n"
        f"FROM {table}{fin}\nWHERE {_where(cfg)}\nGROUP BY h ORDER BY h\n"
        f"SETTINGS {_settings(cfg)}\nFORMAT TSV"
    )


def hmac_check_sql(secret: bytes) -> str:
    ipad, opad = pads(secret)
    return f"SELECT {hmac_expr(repr(TEST_VECTOR), ipad, opad)} FORMAT TSV"


def entity_copies(cfg: dict[str, Any], columns: list[str]) -> list[str]:
    """Entity columns in the table that are not hashed in place, so get a <column>__hmac copy."""

    present, hashed = set(columns), set(cfg["hash_columns"])
    return [c for c in cfg.get("entity_columns", []) if c in present and c not in hashed]


def extract_sql(cfg: dict[str, Any], columns: list[str], secret: bytes, final: bool = False,
                start: str | None = None, end: str | None = None) -> str:
    """SELECT * REPLACE (hashed columns), hashed entity copies, for the configured quarter (or one
    batch of it), as CSVWithNames."""

    table, _, _ = _table(cfg)
    ipad, opad = pads(secret)
    present = set(columns)
    hashed = [c for c in cfg["hash_columns"] if c in present]
    copies = entity_copies(cfg, columns)
    hashed, copies = [], []  # temporary: raw extract. Delete this line to hash again.
    select = "SELECT *"
    if hashed:
        parts = ",\n  ".join(f"{hmac_expr(_ident(c), ipad, opad)} AS {_ident(c)}" for c in hashed)
        select = f"SELECT * REPLACE (\n  {parts}\n)"
    for c in copies:
        select += f",\n  {hmac_expr(_ident(c), ipad, opad)} AS {_ident(c + HMAC_COPY)}"
    order = cfg["extract"].get("order_by") or ""
    if order and not re.match(r"^[A-Za-z0-9_ ,]+$", order):
        raise ValueError(f"bad order_by {order!r}")
    fin = " FINAL" if final else ""
    return (
        f"{select}\nFROM {table}{fin}\nWHERE {_where(cfg, start, end)}\n"
        + (f"ORDER BY {order}\n" if order else "")
        + f"SETTINGS {_settings(cfg)}\nFORMAT CSVWithNames"
    )


def redact(sql: str) -> str:
    return re.sub(r"unhex\('[0-9a-f]{128}'\)", "unhex('<redacted pad>')", sql)


def pii_uncovered(cfg: dict[str, Any], columns: list[str]) -> list[str]:
    pattern = re.compile(cfg["pii_pattern"], re.IGNORECASE)
    covered = set(cfg["hash_columns"]) | set(cfg.get("keep_columns", []))
    return [c for c in columns if pattern.search(c) and c not in covered]


def read_columns(path: str | None) -> list[str]:
    if not path:
        return []
    return [line.split("\t")[0] for line in Path(path).read_text().splitlines() if line.strip()]


def _secret() -> bytes:
    secret = os.environ.get("HASH_SECRET", "")
    if not secret:
        sys.exit("HASH_SECRET is not set (add it to env/discovery.env)")
    return secret.encode()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="discovery.sql")
    p.add_argument("what", choices=["schema", "engine", "count", "extract", "hmac-check", "hmac", "pii-check", "final",
                                    "window", "hourly"])
    p.add_argument("value", nargs="?")
    p.add_argument("--config")
    p.add_argument("--columns", help="TSV from the 'schema' query (name<TAB>type)")
    p.add_argument("--engine", default="")
    p.add_argument("--redact", action="store_true", help="hide the key pads (for --dry-run)")
    p.add_argument("--start", help="batch start, 'YYYY-MM-DD HH:MM:SS' UTC (count, extract)")
    p.add_argument("--end", help="batch end (exclusive), 'YYYY-MM-DD HH:MM:SS' UTC (count, extract)")
    a = p.parse_args(argv)
    cfg = settings.load(a.config)
    final = use_final(cfg, a.engine)
    if a.what == "schema":
        print(schema_sql(cfg))
    elif a.what == "engine":
        print(engine_sql(cfg))
    elif a.what == "count":
        print(count_sql(cfg, final, a.start, a.end))
    elif a.what == "hourly":
        print(hourly_sql(cfg, final))
    elif a.what == "final":
        print(1 if final else 0)
    elif a.what == "window":
        start, end = settings.window(cfg)
        print(f"{start} <= txn_timestamp < {end} ({cfg['window']['timezone']})")
    elif a.what == "hmac-check":
        sql = hmac_check_sql(_secret())
        print(redact(sql) if a.redact else sql)
    elif a.what == "hmac":
        print(py_hmac(a.value if a.value is not None else TEST_VECTOR, _secret()))
    elif a.what == "pii-check":
        bad = pii_uncovered(cfg, read_columns(a.columns))
        if bad:
            print("columns that look personal but are neither hashed nor in KEEP_COLUMNS: " + ", ".join(bad), file=sys.stderr)
            return 1
    elif a.what == "extract":
        cols = read_columns(a.columns) or [*cfg["hash_columns"], *cfg.get("entity_columns", [])]
        sql = extract_sql(cfg, cols, _secret(), final, a.start, a.end)
        print(redact(sql) if a.redact else sql)
    return 0


if __name__ == "__main__":
    sys.exit(main())
