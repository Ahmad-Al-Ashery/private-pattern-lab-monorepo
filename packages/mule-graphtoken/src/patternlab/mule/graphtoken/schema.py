"""Parse one account JSONL record into a neighborhood the encoder can walk."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .constants import ACTIVITY_KEYS, ENDPOINT_KEYS, SPANS

_TOKEN = re.compile(r"^[a-z]+(?:_[a-z]+)*$")


class SchemaError(ValueError):
    pass


@dataclass(frozen=True)
class DeviceLink:
    device_id: str
    payment_count: int
    other_accounts: int


@dataclass(frozen=True)
class AddressLink:
    ip: str
    payment_count: int
    other_accounts: int


@dataclass(frozen=True)
class LinkedAccount:
    account_id: str
    via_devices: tuple[str, ...]
    via_addresses: tuple[str, ...]


@dataclass(frozen=True)
class ParsedExample:
    origin: str
    account_id: str
    observed_through: str | None
    signals: dict[str, float]
    devices: tuple[DeviceLink, ...]
    addresses: tuple[AddressLink, ...]
    accounts: tuple[LinkedAccount, ...]
    call: str | None
    marks: tuple[str, ...] | None
    score: float | None


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError(f"{field} must be numeric, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise SchemaError(f"{field} must be finite")
    return number


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaError(f"{field} must be an object")
    return value


def _marks(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SchemaError("verdict.marks must be a list of tokens")
    for item in value:
        if not _TOKEN.fullmatch(item):
            raise SchemaError(f"verdict.marks contains a non-token: {item!r}")
    return tuple(value)


def _activity(raw: Any) -> dict[str, float]:
    activity = _object(raw, "signals.activity")
    flat: dict[str, float] = {}
    for span in SPANS:
        window = _object(activity.get(span), f"signals.activity.{span}")
        for key in ACTIVITY_KEYS:
            if key not in window:
                raise SchemaError(f"signals.activity.{span}.{key} is required")
            flat[f"{span}/{key}"] = _number(window[key], f"signals.activity.{span}.{key}")
    return flat


def _endpoints(signals: dict[str, Any]) -> dict[str, float]:
    stats = _object(signals.get("graph_stats"), "signals.graph_stats")
    endpoints = _object(signals.get("endpoints"), "signals.endpoints")
    flat: dict[str, float] = {}
    for key in (
        "device_count",
        "ip_count",
        "shared_device_accounts",
        "shared_ip_accounts",
        "multi_shared_accounts",
    ):
        flat[f"endpoints/{key}"] = _number(endpoints[key], f"signals.endpoints.{key}")
    for key in ("neighbor_degree", "bridge_score", "cluster_score"):
        flat[f"endpoints/{key}"] = _number(stats[key], f"signals.graph_stats.{key}")
    missing = [key for key in ENDPOINT_KEYS if f"endpoints/{key}" not in flat]
    if missing:
        raise SchemaError(f"missing endpoint signals: {missing}")
    return flat


def _devices(raw: Any) -> tuple[DeviceLink, ...]:
    if not isinstance(raw, list):
        raise SchemaError("neighborhood.devices must be a list")
    parsed: list[DeviceLink] = []
    for index, item in enumerate(raw):
        row = _object(item, f"devices[{index}]")
        device_id = str(row.get("device_id") or "")
        if not device_id:
            raise SchemaError(f"devices[{index}].device_id is empty")
        parsed.append(
            DeviceLink(
                device_id=device_id,
                payment_count=int(_number(row.get("payment_count"), f"devices[{index}].payment_count")),
                other_accounts=int(_number(row.get("other_accounts"), f"devices[{index}].other_accounts")),
            )
        )
    return tuple(parsed)


def _addresses(raw: Any) -> tuple[AddressLink, ...]:
    if not isinstance(raw, list):
        raise SchemaError("neighborhood.addresses must be a list")
    parsed: list[AddressLink] = []
    for index, item in enumerate(raw):
        row = _object(item, f"addresses[{index}]")
        ip = str(row.get("ip") or "")
        if not ip:
            raise SchemaError(f"addresses[{index}].ip is empty")
        parsed.append(
            AddressLink(
                ip=ip,
                payment_count=int(_number(row.get("payment_count"), f"addresses[{index}].payment_count")),
                other_accounts=int(_number(row.get("other_accounts"), f"addresses[{index}].other_accounts")),
            )
        )
    return tuple(parsed)


def _ids(value: Any, field: str, known: set[str]) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SchemaError(f"{field} must be a list of ids")
    unknown = [item for item in value if item not in known]
    if unknown:
        raise SchemaError(f"{field} names endpoints outside the neighborhood: {unknown}")
    return tuple(value)


def _accounts(
    raw: Any,
    devices: tuple[DeviceLink, ...],
    addresses: tuple[AddressLink, ...],
) -> tuple[LinkedAccount, ...]:
    if not isinstance(raw, list):
        raise SchemaError("neighborhood.accounts must be a list")
    device_ids = {item.device_id for item in devices}
    ips = {item.ip for item in addresses}
    parsed: list[LinkedAccount] = []
    for index, item in enumerate(raw):
        row = _object(item, f"accounts[{index}]")
        account_id = str(row.get("account_id") or "")
        if not account_id:
            raise SchemaError(f"accounts[{index}].account_id is empty")
        linked = LinkedAccount(
            account_id=account_id,
            via_devices=_ids(row.get("via_devices"), f"accounts[{index}].via_devices", device_ids),
            via_addresses=_ids(row.get("via_addresses"), f"accounts[{index}].via_addresses", ips),
        )
        if not linked.via_devices and not linked.via_addresses:
            raise SchemaError(f"accounts[{index}] shares no endpoint")
        parsed.append(linked)
    return tuple(parsed)


def parse_record(record: dict[str, Any], *, require_call: bool = True) -> ParsedExample:
    if not isinstance(record, dict):
        raise SchemaError("each line must be an object")
    account_id = str(record.get("account_id") or "")
    if not account_id:
        raise SchemaError("account_id is required")
    signals = _object(record.get("signals"), "signals")
    span = signals.get("span")
    if list(span or []) != list(SPANS):
        raise SchemaError("signals.span must be day, week, month, quarter")
    neighborhood = _object(signals.get("neighborhood"), "signals.neighborhood")
    flat = _activity(signals.get("activity"))
    flat.update(_endpoints(signals))
    verdict = record.get("verdict")
    call = None
    marks = None
    score = None
    if verdict is not None or require_call:
        verdict_obj = _object(verdict, "verdict")
        call = str(verdict_obj.get("call") or "")
        if require_call and call not in {"mule", "not_mule"}:
            raise SchemaError("verdict.call must be mule or not_mule")
        if "marks" in verdict_obj and verdict_obj["marks"] is not None:
            marks = _marks(verdict_obj["marks"])
        if "score" in verdict_obj and verdict_obj["score"] is not None:
            score = _number(verdict_obj["score"], "verdict.score")
            if not 0.0 <= score <= 1.0:
                raise SchemaError("verdict.score must be inside [0, 1]")
    observed = record.get("observed_through")
    if observed is not None:
        observed = str(observed)
    devices = _devices(neighborhood.get("devices"))
    addresses = _addresses(neighborhood.get("addresses"))
    return ParsedExample(
        origin=str(record.get("origin") or ""),
        account_id=account_id,
        observed_through=observed,
        signals=flat,
        devices=devices,
        addresses=addresses,
        accounts=_accounts(neighborhood.get("accounts"), devices, addresses),
        call=call,
        marks=marks,
        score=score,
    )


def load_jsonl(path: str | Path, *, require_call: bool = True) -> list[ParsedExample]:
    examples: list[ParsedExample] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            text = line.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
                examples.append(parse_record(record, require_call=require_call))
            except (json.JSONDecodeError, SchemaError) as exc:
                raise SchemaError(f"{path}:{line_number}: {exc}") from exc
    return examples


def iter_raw(path: str | Path) -> Iterable[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if text:
                yield json.loads(text)
