"""Discover DNS policy writer and enforcement observations through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

DEFAULTS = {"max_age": 180, "report_age": 120, "probe_age": 1800, "delay_warn": 15, "delay_crit": 30}
LIMITS = {"max_age": [30, 86400], "report_age": [10, 3600], "probe_age": [10, 86400], "delay_warn": [0, 3600], "delay_crit": [0, 3600]}
WIDTHS = {"writer": 4, "effect": 7, "nodes": 5}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_dns_policy_status(string_table):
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


agent_section_dns_policy_status = AgentSection(name="dns_policy_status", parse_function=parse_dns_policy_status)


def discover_dns_policy_writer(section):
    """Discover one service when this agent section is installed."""
    yield Service()


def _dns_policy_writer(row, params, section):
    stamp, writers, overdue, visible = row
    _age(stamp, params["report_age"])
    _integer(writers, overdue)
    _binary(visible)
    ok = writers == 1 and not overdue and visible
    yield Result(state=State.OK if ok else State.CRIT,
                 summary=f"{writers} writers, {overdue} overdue, evidence {'complete' if visible else 'incomplete'}")
    yield Metric("dns_policy_writers", writers)
    yield Metric("dns_policy_overdue", overdue)


def check_dns_policy_writer(params, section):
    """Policy writer exclusivity, overdue rules and evidence. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "writer", "-", _dns_policy_writer)


check_plugin_dns_policy_writer = CheckPlugin(
    name="dns_policy_writer", sections=["dns_policy_status"], service_name="DNS policy writer",
    discovery_function=discover_dns_policy_writer, check_function=check_dns_policy_writer,
    check_ruleset_name="dns_policy_status", check_default_parameters=DEFAULTS,
)


def discover_dns_policy_effect(section):
    """Discover one service when this agent section is installed."""
    yield Service()


def _dns_policy_effect(row, params, section):
    stamp, probe, minimum, required, verified, ok, delay = row
    _age(stamp, params["report_age"])
    _age(probe, params["probe_age"])
    _integer(minimum, required, verified)
    _binary(ok)
    if not minimum or probe > stamp + 5:
        raise ValueError
    valid = ok and minimum <= required == verified
    level = _severity(delay, params, "delay") if valid else State.CRIT
    yield Result(state=level, summary=f"{verified}/{required} nodes, minimum {minimum}, "
                 f"controls {'passed' if ok else 'failed'}, worst delay {delay:g} s")
    yield Metric("dns_policy_verified", verified)
    yield Metric("dns_policy_delay", delay, levels=(params["delay_warn"], params["delay_crit"]))


def check_dns_policy_effect(params, section):
    """Verified DNS policy application and removal delay. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "effect", "-", _dns_policy_effect)


check_plugin_dns_policy_effect = CheckPlugin(
    name="dns_policy_effect", sections=["dns_policy_status"], service_name="DNS RPZ effect",
    discovery_function=discover_dns_policy_effect, check_function=check_dns_policy_effect,
    check_ruleset_name="dns_policy_status", check_default_parameters=DEFAULTS,
)


def discover_dns_policy_node(section):
    """Discover stable identifiers from the observed inventory."""
    rows = section.get("tables", {}).get("nodes") or {}
    for key in sorted(rows):
        if key != "-":
            yield Service(item=key)


def _dns_policy_node(row, params, section):
    stamp, probe, present, ok, delay = row
    _age(stamp, params["report_age"])
    _age(probe, params["probe_age"])
    _binary(present, ok)
    if probe > stamp + 5:
        raise ValueError
    if not present or not ok:
        yield Result(state=State.CRIT, summary="Missing or failed resolver evidence")
        return
    yield Result(state=_severity(delay, params, "delay"), summary=f"Verified, worst delay {delay:g} s")
    yield Metric("dns_policy_delay", delay, levels=(params["delay_warn"], params["delay_crit"]))


def check_dns_policy_node(item, params, section):
    """Individual frontend, backend, control and serial confirmation. Validate samples before producing metrics."""
    yield from _evaluate(section, params, "nodes", item, _dns_policy_node)


check_plugin_dns_policy_node = CheckPlugin(
    name="dns_policy_node", sections=["dns_policy_status"], service_name="DNS policy node %s",
    discovery_function=discover_dns_policy_node, check_function=check_dns_policy_node,
    check_ruleset_name="dns_policy_status", check_default_parameters=DEFAULTS,
)
