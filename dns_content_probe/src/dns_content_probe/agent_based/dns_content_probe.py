"""Discover DNS response content probe observations through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

DEFAULTS = {"max_age": 180, "latency_warn": 500, "latency_crit": 1000}
LIMITS = {"max_age": [30, 86400], "latency_warn": [0, 5000], "latency_crit": [0, 5000]}
WIDTHS = {"targets": 7, "coverage": 1}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_dns_content_probe(string_table):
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


agent_section_dns_content_probe = AgentSection(name="dns_content_probe", parse_function=parse_dns_content_probe)


def discover_dns_content_probe(section):
    """Discover stable identifiers from the observed inventory."""
    rows = section.get("tables", {}).get("targets") or {}
    for key in sorted(rows):
        if key != "-":
            yield Service(item=key)


def _dns_content_probe(row, params, section):
    udp, tcp, wrong, servfail, timeouts, errors, latency = row
    _integer(*row[:-1])
    if udp > 4 or tcp > 4 or udp + tcp != sum(row[2:6]):
        raise ValueError
    level = State.CRIT if udp + tcp else _severity(latency, params, "latency")
    yield Result(state=level, summary=f"{8-udp-tcp}/8 correct, {udp} UDP and {tcp} TCP failures, "
                 f"{wrong} wrong, {servfail} SERVFAIL, {timeouts} timeout, {errors} transport, max {latency:g} ms")
    yield Metric("dns_probe_failed", udp + tcp)
    yield Metric("dns_probe_udp_errors", udp)
    yield Metric("dns_probe_tcp_errors", tcp)
    yield Metric("dns_probe_max_ms", latency, levels=(params["latency_warn"], params["latency_crit"]))


def check_dns_content_probe(item, params, section):
    """Controlled UDP and TCP DNS response content. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "targets", item, _dns_content_probe)


check_plugin_dns_content_probe = CheckPlugin(
    name="dns_content_probe", sections=["dns_content_probe"], service_name="DNS content %s",
    discovery_function=discover_dns_content_probe, check_function=check_dns_content_probe,
    check_ruleset_name="dns_content_probe", check_default_parameters=DEFAULTS,
)


def discover_dns_content_coverage(section):
    """Discover one service when this agent section is installed."""
    yield Service()


def _dns_content_coverage(row, params, section):
    count, = row
    _integer(count)
    targets = section["tables"]["targets"]
    if not 1 <= count <= 4 or not targets or count != len(targets):
        raise ValueError
    yield Result(state=State.OK, summary=f"{count} configured DNS targets, see individual results")


def check_dns_content_coverage(params, section):
    """Coverage of configured DNS probes. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "coverage", "-", _dns_content_coverage)


check_plugin_dns_content_coverage = CheckPlugin(
    name="dns_content_coverage", sections=["dns_content_probe"], service_name="DNS content targets",
    discovery_function=discover_dns_content_coverage, check_function=check_dns_content_coverage,
    check_ruleset_name="dns_content_probe", check_default_parameters=DEFAULTS,
)
