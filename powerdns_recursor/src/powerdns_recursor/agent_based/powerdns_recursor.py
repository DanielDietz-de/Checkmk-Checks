"""Discover PowerDNS Recursor and RPZ observations through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State, get_value_store

DEFAULTS = {"max_age": 180}
LIMITS = {"max_age": [30, 86400]}
WIDTHS = {"counters": 4, "zones": 4}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_powerdns_recursor(string_table):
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


agent_section_powerdns_recursor = AgentSection(name="powerdns_recursor", parse_function=parse_powerdns_recursor)


def discover_powerdns_recursor(section):
    """Discover one service when this agent section is installed."""
    yield Service()


def _powerdns_recursor(row, params, section):
    _integer(*row)
    yield Result(state=State.OK, summary=f"{row[0]} questions, {row[1]} SERVFAIL since start")
    names = ("questions", "servfail", "hits", "misses")
    store = get_value_store()
    stamp = section["ts"]
    previous = store.get("pdns_baseline")
    for name, value in zip(names, row):
        yield Metric("pdns_" + name + "_total", value)
    # Repeated cached observations do not produce artificial zero rates.
    if previous and stamp > previous[0] and all(x >= y for x, y in zip(row, previous[1:])):
        for name, value, old in zip(names, row, previous[1:]):
            yield Metric("pdns_" + name + "_rate", (value - old) / (stamp - previous[0]))
    if not previous or stamp != previous[0]:
        store["pdns_baseline"] = [stamp, *row]
    if section["tables"]["zones"] is None:
        yield Result(state=State.UNKNOWN, summary="RPZ inventory unavailable")


def check_powerdns_recursor(params, section):
    """Recursor questions, SERVFAIL answers and cache counters. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "counters", "-", _powerdns_recursor)


check_plugin_powerdns_recursor = CheckPlugin(
    name="powerdns_recursor", sections=["powerdns_recursor"], service_name="DNS Recursor",
    discovery_function=discover_powerdns_recursor, check_function=check_powerdns_recursor,
    check_ruleset_name="powerdns_recursor", check_default_parameters=DEFAULTS,
)


def discover_powerdns_recursor_rpz(section):
    """Discover stable identifiers from the observed inventory."""
    rows = section.get("tables", {}).get("zones") or {}
    for key in sorted(rows):
        if key != "-":
            yield Service(item=key)


def _powerdns_recursor_rpz(row, params, section):
    present, serial, records, failures = row
    _binary(present)
    _integer(serial, records, failures)
    if serial > 2**32 - 1:
        raise ValueError
    if not present:
        yield Result(state=State.CRIT, summary="Required RPZ missing")
        return
    yield Result(state=State.OK, summary=f"Serial {serial}, {records} records, {failures} failed transfers since start")
    yield Metric("pdns_rpz_serial", serial)
    yield Metric("pdns_rpz_records", records)
    yield Metric("pdns_rpz_failures_total", failures)


def check_powerdns_recursor_rpz(item, params, section):
    """Loaded response policy zone and transfer statistics. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "zones", item, _powerdns_recursor_rpz)


check_plugin_powerdns_recursor_rpz = CheckPlugin(
    name="powerdns_recursor_rpz", sections=["powerdns_recursor"], service_name="DNS RPZ %s",
    discovery_function=discover_powerdns_recursor_rpz, check_function=check_powerdns_recursor_rpz,
    check_ruleset_name="powerdns_recursor", check_default_parameters=DEFAULTS,
)
