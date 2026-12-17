"""Discover Zeek DNS sensor health observations through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

DEFAULTS = {"max_age": 180, "drops_warn": 10, "drops_crit": 100, "proof_warn": 90, "proof_crit": 180}
LIMITS = {"max_age": [30, 86400], "drops_warn": [0, 10000], "drops_crit": [0, 10000], "proof_warn": [1, 86400], "proof_crit": [1, 86400]}
WIDTHS = {"stats": 3, "paths": 1}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_zeek_dns(string_table):
    """Distinguish a valid empty inventory from broken or duplicate agent data."""
    try:
        if len(string_table) != 1 or len(string_table[0]) != 1:
            raise ValueError
        raw = string_table[0][0]
        if len(raw) > 524288:
            raise ValueError
        version, stamp, tables = json.loads(raw, object_pairs_hook=_unique)
        if (type(version) is not int or version != 1 or type(stamp) is not int
                or type(tables) is not dict or set(tables) != set(WIDTHS)):
            raise ValueError
        for key, rows in tables.items():
            if rows is None:
                continue
            if type(rows) is not dict or len(rows) > 1536:
                raise ValueError
            for name, row in rows.items():
                if name != "-" and not re.fullmatch(r"[a-zA-Z0-9_\[\]:][a-zA-Z0-9_.:\[\]-]{0,159}", name):
                    raise ValueError
                if row is not None and (type(row) is not list or len(row) != WIDTHS[key]
                        or not all(type(v) in (int, float) and math.isfinite(v)
                                   and 0 <= v <= 2**64 - 1 for v in row)):
                    rows[name] = None
        return {"ts": stamp, "tables": tables}
    except (ValueError, TypeError, RecursionError, OverflowError):
        return {"error": True}


def _integer(*fields):
    if any(type(value) is not int for value in fields):
        raise ValueError


def _binary(*fields):
    _integer(*fields)
    if any(v > 1 for v in fields):
        raise ValueError


def _age(stamp, maximum):
    _integer(stamp)
    age = time.time() - stamp
    if not -5 <= age <= maximum:
        raise ValueError
    return max(0, age)


def _severity(value, params, prefix):
    warn, crit = params[prefix + "_warn"], params[prefix + "_crit"]
    if warn >= crit:
        raise ValueError
    return State.CRIT if value > crit else State.WARN if value > warn else State.OK


def _evaluate(section, params, table, item, evaluate):
    """Fail closed on missing source data. Keep a removed item critical until reviewed."""
    try:
        settings = {**DEFAULTS, **params}
        for key, (low, high) in LIMITS.items():
            value = settings[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError
        _age(section["ts"], settings["max_age"])
        rows = section["tables"][table]
        if rows is None:
            raise ValueError
        if item not in rows and item != "-":
            yield Result(state=State.CRIT, summary="Previously monitored item is missing")
            return
        values = rows[item]
        if values is None:
            raise ValueError
        results = list(evaluate(values, settings, section))
    except (ValueError, TypeError, LookupError, OverflowError):
        yield Result(state=State.UNKNOWN, summary="Unavailable, stale or invalid data or settings")
        return
    yield from results


agent_section_zeek_dns = AgentSection(name="zeek_dns", parse_function=parse_zeek_dns)


def discover_zeek_dns_packets(section):
    """Keep the original standalone service only when statistics are selected."""
    if section.get("tables", {}).get("stats") != {}:
        yield Service()


def _zeek_dns_packets(row, params, section):
    stamp, processed, dropped = row
    _age(stamp, params["max_age"])
    _integer(processed, dropped)
    if not processed + dropped:
        raise ValueError
    percent = 100 * dropped / (processed + dropped)
    level = _severity(percent * 100, params, "drops")
    yield Result(state=level, summary=f"{percent:.3f}% lost, {processed} processed")
    yield Metric("zeek_dns_drop_pct", percent, levels=(params["drops_warn"]/100, params["drops_crit"]/100))
    yield Metric("zeek_dns_drops", dropped)
    yield Metric("zeek_dns_processed", processed)
    if not section["tables"]["paths"]:
        yield Result(state=State.UNKNOWN, summary="DNS proof source unavailable")


def check_zeek_dns_packets(params, section):
    """Packets processed and dropped in a Zeek statistics interval. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "stats", "-", _zeek_dns_packets)


check_plugin_zeek_dns_packets = CheckPlugin(
    name="zeek_dns_packets", sections=["zeek_dns"], service_name="DNS Zeek packets",
    discovery_function=discover_zeek_dns_packets, check_function=check_zeek_dns_packets,
    check_ruleset_name="zeek_dns", check_default_parameters=DEFAULTS,
)


def discover_zeek_dns_proof(section):
    """Discover stable identifiers from the observed inventory."""
    rows = section.get("tables", {}).get("paths") or {}
    for key in sorted(rows):
        if key != "-":
            yield Service(item=key)


def _zeek_dns_proof(row, params, section):
    stamp, = row
    _integer(stamp)
    if not stamp:
        yield Result(state=State.CRIT, summary="No matching positive DNS proof in the current log window")
        return
    age = int(_age(stamp, float("inf")))
    yield Result(state=_severity(age, params, "proof"), summary=f"Last valid proof {age} s ago")
    yield Metric("zeek_dns_proof_age", age, levels=(params["proof_warn"], params["proof_crit"]))


def check_zeek_dns_proof(item, params, section):
    """Age of the expected DNS canary in Zeek. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "paths", item, _zeek_dns_proof)


check_plugin_zeek_dns_proof = CheckPlugin(
    name="zeek_dns_proof", sections=["zeek_dns"], service_name="DNS Zeek proof %s",
    discovery_function=discover_zeek_dns_proof, check_function=check_zeek_dns_proof,
    check_ruleset_name="zeek_dns", check_default_parameters=DEFAULTS,
)
