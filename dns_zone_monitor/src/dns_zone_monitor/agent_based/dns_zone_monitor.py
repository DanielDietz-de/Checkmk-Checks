"""Expose independent external-DNS states and honestly labelled DNS inventory.

The special-agent JSON is untrusted input. Validate its bounds and structure
before discovery. An unavailable AXFR cannot override direct-query findings.
Legacy complete-zone payloads keep their five original services.
"""

import json
import math
import re
import time
import unicodedata

from cmk.agent_based.v2 import (
    AgentSection,
    CheckPlugin,
    InventoryPlugin,
    Metric,
    Result,
    Service,
    State,
    TableRow,
)

LEGACY_KINDS = ("Collection", "Integrity", "Changes", "Replication", "Resolution")
KINDS = LEGACY_KINDS + ("Availability", "Delegation", "Coverage", "Baseline")
MAX_SECTION = 32 * 1024 * 1024
MAX_LINE = 20 * 1024 * 1024
MAX_RECORDS = 20000
MAX_AGE = 300
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_HEX = re.compile(r"(?:[a-f0-9]{2})*\Z")
_TYPE = re.compile(r"[A-Z][A-Z0-9-]{0,20}\Z")


def _safe_text(value: str) -> str:
    """Render control characters and performance-data delimiters as literal text."""
    return "".join(
        f"\\x{ord(char):02x}" if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char == "|" else char
        for char in value
    )


def _text(value, label: str, maximum: int = 8192, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not value and not empty):
        raise ValueError(f"Invalid DNS {label}")
    return value


def _integer(value, label: str, maximum: int = 10000000) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"Invalid DNS {label}")
    return value


def _timestamp(value, label: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 2**53 or not math.isfinite(value):
        raise ValueError(f"Invalid DNS {label}")
    return value


def _name(value, label: str) -> str:
    name = _text(value, label, 1024)
    if name == "." or not name.endswith(".") or any(not 33 <= ord(char) < 127 or char == "|" for char in name):
        raise ValueError(f"Invalid DNS {label}")
    return name


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key in DNS section")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Non-finite JSON number in DNS section")


def _modern(data) -> bool:
    return data.get("mode") == "external" or any(key in data for key in ("collection", "coverage", "baseline"))


def _status(value, kind: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid DNS {kind} status")
    _integer(value.get("state"), "status state", 3)
    _text(value.get("summary"), "status summary")
    details = value.get("details", [])
    if not isinstance(details, list) or len(details) > 100:
        raise ValueError("Invalid DNS status details")
    for detail in details:
        _text(detail, "status detail", empty=True)
    if kind == "Changes":
        _integer(value.get("count"), "change count")
    if kind == "Resolution":
        _integer(value.get("checked"), "query count")
    if kind == "Coverage":
        checked = _integer(value.get("checked"), "completed coverage count")
        expected = _integer(value.get("expected"), "expected coverage count")
        if checked > expected or type(value.get("full_zone")) is not bool:
            raise ValueError("Invalid DNS coverage accounting")


def _records(value) -> None:
    if not isinstance(value, list) or len(value) > MAX_RECORDS:
        raise ValueError("Invalid DNS record collection")
    for entry in value:
        if not isinstance(entry, list) or len(entry) != 5:
            raise ValueError("Invalid DNS record")
        owner, kind, ttl, wire, display = entry
        _name(owner, "record owner")
        if not isinstance(kind, str) or not _TYPE.fullmatch(kind):
            raise ValueError("Invalid DNS record type")
        _integer(ttl, "record TTL", 2147483647)
        if not isinstance(wire, str) or len(wire) > 131070 or not _HEX.fullmatch(wire):
            raise ValueError("Invalid DNS record wire data")
        _text(display, "record display", 262144, empty=True)


def _payload(data) -> None:
    if not isinstance(data, dict):
        raise ValueError("Invalid DNS zone payload")
    _name(data.get("zone"), "zone name")
    if type(data.get("ok")) is not bool:
        raise ValueError("Invalid DNS processing status")
    if "mode" in data and data["mode"] not in ("external", "zone"):
        raise ValueError("Invalid DNS monitoring mode")
    if not data["ok"]:
        _text(data.get("error", "Collection failed"), "error")
        return
    _timestamp(data.get("observed_at"), "observation timestamp")
    _records(data.get("records"))
    if _modern(data):
        for kind in KINDS:
            _status(data.get(kind.lower()), kind)
        source = data.get("inventory_source")
        if source not in ("approved_baseline", "live_snapshot", "none"):
            raise ValueError("Invalid DNS inventory source")
        if source == "none":
            if data["records"] or data.get("hash") is not None or data.get("inventory_observed_at") is not None:
                raise ValueError("Empty inventory carries DNS data")
        else:
            _timestamp(data.get("inventory_observed_at"), "inventory reference timestamp")
            if not isinstance(data.get("hash"), str) or not _HASH.fullmatch(data["hash"]):
                raise ValueError("Invalid DNS inventory identity")
    else:
        if not isinstance(data.get("hash"), str) or not _HASH.fullmatch(data["hash"]):
            raise ValueError("Invalid DNS snapshot identity")
        for kind in ("Changes", "Replication", "Resolution"):
            _status(data.get(kind.lower()), kind)


def parse_dns_zone_monitor(string_table):
    """Reject duplicate, malformed and oversized payloads instead of accepting partial data."""
    if len(string_table) > 16:
        raise ValueError("Too many DNS zones")
    result = {}
    total = 0
    for row in string_table:
        if len(row) != 1 or not isinstance(row[0], str):
            raise ValueError("Invalid DNS zone section")
        total += len(row[0])
        if len(row[0]) > MAX_LINE or total > MAX_SECTION:
            raise ValueError("DNS zone section exceeds size bound")
        try:
            data = json.loads(row[0], object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("Malformed DNS zone JSON") from exc
        _payload(data)
        zone = data["zone"]
        if zone in result:
            raise ValueError("Duplicate DNS zone section")
        result[zone] = data
    return result


def discover_dns_zone_monitor(section):
    """Keep independent services discoverable even when the initial collection fails."""
    for zone, data in section.items():
        for kind in KINDS if _modern(data) else LEGACY_KINDS:
            yield Service(item=f"{zone} {kind}")


def _fresh(timestamp) -> bool:
    return type(timestamp) in (int, float) and 0 <= timestamp <= 2**53 and math.isfinite(timestamp) and -5 <= time.time() - timestamp <= MAX_AGE


def check_dns_zone_monitor(item, section):
    """Report each collector status independently, including AXFR failures and known drift."""
    if " " not in item:
        yield Result(state=State.UNKNOWN, summary="Invalid DNS service item")
        return
    zone, kind = item.rsplit(" ", 1)
    if kind not in KINDS:
        yield Result(state=State.UNKNOWN, summary="Unknown DNS service kind")
        return
    data = section.get(zone)
    if not data or not data.get("ok"):
        yield Result(
            state=State.CRIT if kind == "Collection" else State.UNKNOWN,
            summary=_safe_text((data or {}).get("error", "Zone missing from collector")),
        )
        return
    if not _fresh(data.get("observed_at")):
        yield Result(
            state=State.CRIT if kind == "Collection" else State.UNKNOWN,
            summary="Stale zone monitoring observation",
        )
        return
    if not _modern(data) and kind in ("Collection", "Integrity"):
        yield Result(state=State.OK, summary=f"{len(data['records'])} resource records; SHA-256 {data['hash']}")
        yield Metric("dns_zone_records", len(data["records"]))
        return
    status = data.get(kind.lower())
    if not isinstance(status, dict):
        yield Result(state=State.UNKNOWN, summary="Service status absent from collector")
        return
    level = status["state"]
    summary = status["summary"]
    if kind == "Coverage":
        # A future collector bug must not turn a partial pass into a green service.
        if status["checked"] < status["expected"] and level in (0, 1):
            level = 3
            summary += "; direct checks are incomplete"
        elif not status["full_zone"] and level == 0:
            level = 1
            summary += "; unknown DNS names cannot be excluded"
    yield Result(state=State(level), summary=_safe_text(summary))
    for detail in status.get("details", []):
        if detail:
            yield Result(state=State.OK, notice=_safe_text(detail))
    if kind == "Changes":
        yield Metric("dns_zone_changed_rrsets", status["count"])
    elif kind == "Resolution":
        yield Metric("dns_zone_queries", status["checked"])
    elif kind == "Coverage":
        yield Metric("dns_zone_checked_rrsets", status["checked"])
        yield Metric("dns_zone_expected_rrsets", status["expected"])
    elif kind == "Baseline" and data.get("inventory_source") == "approved_baseline":
        yield Metric("dns_zone_records", len(data["records"]))


def inventory_dns_zone_monitor(section):
    """Inventory references explicitly, never refresh old snapshots by relabelling them live."""
    for zone, data in section.items():
        if not data.get("ok") or not _fresh(data.get("observed_at")):
            continue
        if _modern(data):
            source = data["inventory_source"]
            timestamp = data["inventory_observed_at"]
            if source == "none" or (source == "live_snapshot" and not _fresh(timestamp)):
                continue
        else:
            source = "live_snapshot"
            timestamp = data["observed_at"]
        for owner, kind, ttl, wire, display in data["records"]:
            yield TableRow(
                path=["networking", "dns_zone_records"],
                key_columns={"zone": zone, "owner": owner, "type": kind, "rdata_wire": wire},
                inventory_columns={
                    "ttl": ttl,
                    "rdata": _safe_text(display),
                    "source": source,
                    "reference_timestamp": int(timestamp),
                },
            )


agent_section_dns_zone_monitor = AgentSection(name="dns_zone_monitor", parse_function=parse_dns_zone_monitor)
check_plugin_dns_zone_monitor = CheckPlugin(
    name="dns_zone_monitor",
    service_name="DNS Zone %s",
    discovery_function=discover_dns_zone_monitor,
    check_function=check_dns_zone_monitor,
)
inventory_plugin_dns_zone_monitor = InventoryPlugin(
    name="dns_zone_monitor", inventory_function=inventory_dns_zone_monitor,
)
