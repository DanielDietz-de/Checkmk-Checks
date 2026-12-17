"""Discover dnsdist backend health observations through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

DEFAULTS = {"max_age": 180}
LIMITS = {"max_age": [30, 86400]}
WIDTHS = {"pool": 4, "members": 2}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_dnsdist_backends(string_table):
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


agent_section_dnsdist_backends = AgentSection(name="dnsdist_backends", parse_function=parse_dnsdist_backends)


def discover_dnsdist_backends(section):
    """Discover one service when this agent section is installed."""
    yield Service()


def _dnsdist_backends(row, params, section):
    up, count, minimum, qps = row
    _integer(up, count, minimum)
    if not 0 < minimum <= 1024 or not up <= count <= 1024:
        raise ValueError
    members = section["tables"]["members"]
    if members is None or len(members) != count or any(
            v is None or type(v[0]) is not int or v[0] not in (0, 1) for v in members.values()
    ) or sum(v[0] for v in members.values()) != up:
        raise ValueError
    level = State.CRIT if not up else State.WARN if up < max(count, minimum) else State.OK
    yield Result(state=level, summary=f"{up}/{count} up, minimum {minimum}, {qps:g} queries/s")
    yield Metric("dnsdist_up", up)
    yield Metric("dnsdist_total", count)
    yield Metric("dnsdist_backend_qps", qps)


def check_dnsdist_backends(params, section):
    """Backend availability and aggregate queries per second. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "pool", "-", _dnsdist_backends)


check_plugin_dnsdist_backends = CheckPlugin(
    name="dnsdist_backends", sections=["dnsdist_backends"], service_name="DNS Backends",
    discovery_function=discover_dnsdist_backends, check_function=check_dnsdist_backends,
    check_ruleset_name="dnsdist_backends", check_default_parameters=DEFAULTS,
)


def discover_dnsdist_backend(section):
    """Discover stable identifiers from the observed inventory."""
    rows = section.get("tables", {}).get("members") or {}
    for key in sorted(rows):
        if key != "-":
            yield Service(item=key)


def _dnsdist_backend(row, params, section):
    up, rate = row
    _binary(up)
    yield Result(state=State.OK if up else State.CRIT, summary=f"{'Up' if up else 'Down'}, {rate:g} queries/s")
    yield Metric("dnsdist_backend_qps", rate)


def check_dnsdist_backend(item, params, section):
    """State and query rate of one discovered dnsdist backend. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "members", item, _dnsdist_backend)


check_plugin_dnsdist_backend = CheckPlugin(
    name="dnsdist_backend", sections=["dnsdist_backends"], service_name="DNS backend %s",
    discovery_function=discover_dnsdist_backend, check_function=check_dnsdist_backend,
    check_ruleset_name="dnsdist_backends", check_default_parameters=DEFAULTS,
)
