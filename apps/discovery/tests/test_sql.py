import hashlib
import hmac
import re

import pytest

from discovery import settings, sql


def _sql_semantics(value: str, secret: bytes) -> str:
    """What the generated ClickHouse expression computes, step by step in Python."""

    ipad, opad = sql.pads(secret)
    inner = hashlib.sha256(bytes.fromhex(ipad) + value.encode()).digest()
    return hashlib.sha256(bytes.fromhex(opad) + inner).hexdigest().upper()


@pytest.mark.parametrize("secret", [b"my_secret_key", b"k", b"x" * 64, b"long-" * 30])
@pytest.mark.parametrize("value", ["user_123", "", "ACC-0001", "Ünïcode name"])
def test_sql_hmac_equals_python_hmac(secret, value):
    assert _sql_semantics(value, secret) == hmac.new(secret, value.encode(), hashlib.sha256).hexdigest().upper()
    assert sql.py_hmac(value, secret) == _sql_semantics(value, secret)


def test_extract_query_shape():
    cfg = settings.load()
    cfg["window"]["year"] = 2026
    cols = ["id", "txn_id", "txn_timestamp", "customer_id", "payee_name", "transaction_amount_value"]
    q = sql.extract_sql(cfg, cols, b"s3cret")
    assert "SELECT * REPLACE (" in q
    for c in ("id", "customer_id", "payee_name"):
        assert f"AS `{c}`" in q
    assert "AS `payer_name`" not in q  # not in the table -> not replaced
    assert "toDateTime64('2026-01-01 00:00:00', 3, 'UTC')" in q
    assert "txn_timestamp <  toDateTime64('2026-04-01 00:00:00', 3, 'UTC')" in q
    assert "LIMIT" not in q
    assert q.rstrip().endswith("FORMAT CSVWithNames")
    assert "max_threads = 2" in q and "priority = 10" in q
    assert "s3cret" not in q
    red = sql.redact(q)
    assert not re.search(r"[0-9a-f]{128}", red)


def test_final_only_for_replacing_engines():
    cfg = settings.load()
    assert sql.use_final(cfg, "ReplicatedReplacingMergeTree")
    assert not sql.use_final(cfg, "MergeTree")


def test_pii_check_flags_unhashed_personal_columns(monkeypatch):
    cfg = settings.load()
    cols = ["id", "customer_name", "phone_number", "txn_type", "transaction_amount_value"]
    assert sql.pii_uncovered(cfg, cols) == ["phone_number"]
    monkeypatch.setenv("KEEP_COLUMNS", "phone_number")
    assert sql.pii_uncovered(settings.load(), cols) == []


def test_quarter_window():
    cfg = settings.load()
    cfg["window"].update(year=2026, quarter=4)
    assert settings.window(cfg) == ("2026-10-01 00:00:00", "2027-01-01 00:00:00")
