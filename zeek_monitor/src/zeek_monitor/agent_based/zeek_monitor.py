"""Discover Zeek standalone and cluster health through Checkmk Agent Based API v2.

Validate the complete bounded envelope and independently evaluate each service.
An unavailable section, stale snapshot or invalid counter never becomes OK.
Keep discovery stable during failures and report disappeared monitored items.
"""
import json
import math
import re
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

DEFAULTS = {
    "max_age": 180,
    "heartbeat": 660,
    "process_age": 180,
    "loss_age": 2100,
    "min_acks": 10,
    "drops_warn": 10,
    "drops_crit": 100,
    "lag_warn": 1000,
    "lag_crit": 5000,
    "tcp_warn": 100,
    "tcp_crit": 500,
    "cpu_warn": 85,
    "cpu_crit": 98,
    "log_warn": 600,
    "log_crit": 1800,
}
LIMITS = {
    "max_age": (30, 86400),
    "heartbeat": (5, 86400),
    "process_age": (5, 86400),
    "loss_age": (5, 86400),
    "min_acks": (1, 10000000),
    "drops_warn": (0, 10000),
    "drops_crit": (1, 10000),
    "lag_warn": (0, 86400000),
    "lag_crit": (1, 86400000),
    "tcp_warn": (0, 10000),
    "tcp_crit": (1, 10000),
    "cpu_warn": (0, 100000),
    "cpu_crit": (1, 100000),
    "log_warn": (0, 604800),
    "log_crit": (1, 604800),
}
WIDTHS = {"cluster": 3, "peers": 7, "captures": 5, "processes": 5, "loss": 4, "logs": 3}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse_zeek_monitor(string_table):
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
                if (name == "-") != (key == "cluster") or (name != "-" and
                        not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,95}", name)):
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
        for prefix in ("drops", "lag", "tcp", "cpu", "log"):
            if settings[prefix + "_warn"] >= settings[prefix + "_crit"]:
                raise ValueError
        _age(section["ts"], settings["max_age"])
        rows = section["tables"][table]
        if rows is None:
            raise ValueError
        if item not in rows and item != "-":
            if table == "logs":
                yield Result(state=State.OK, summary="Optional stream inactive or no longer selected")
            else:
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


agent_section_zeek_monitor = AgentSection(name="zeek_monitor", parse_function=parse_zeek_monitor)


def _stale(stamp, maximum):
    """Distinguish a missing or expired source from invalid/future timestamps."""
    return stamp == 0 or _age(stamp, float("inf")) > maximum


def _inventory(row, params, section):
    minimum, telemetry, loss = row
    _integer(minimum)
    _binary(telemetry, loss)
    tables = section["tables"]
    if minimum > 256 or not tables["peers"] or tables["captures"] is None:
        raise ValueError
    absent = []
    invalid = []
    fresh = {}
    for key in ("peers", "captures"):
        fresh[key] = 0
        for name, values in tables[key].items():
            if values is None:
                invalid.append(name)
            elif _stale(values[0], params["heartbeat"]):
                absent.append(name)
            else:
                fresh[key] += 1
    for key, enabled in (("loss", loss), ("processes", telemetry), ("logs", True)):
        if not enabled:
            continue
        if tables[key] is None or (not tables[key] and key != "logs"):
            invalid.append(key)
        elif any(value is None for value in tables[key].values()):
            invalid.append(key)
    active = fresh["captures"]
    message = f"{fresh['peers']} current peers, {active} capture sources (minimum {minimum})"
    if absent:
        message += ", missing or stale: " + ", ".join(sorted(set(absent))[:8])
    if invalid:
        message += ", unavailable: " + ", ".join(sorted(set(invalid))[:8])
    state = State.CRIT if absent or active < minimum else State.UNKNOWN if invalid else State.OK
    yield Result(state=state, summary=message)
    yield Metric("zeek_monitor_peers", fresh["peers"])
    yield Metric("zeek_monitor_captures", active)


def _peer(row, params, section):
    stamp, memory, events, tcp, udp, icmp, packets = row
    _integer(*row)
    if _stale(stamp, params["heartbeat"]):
        yield Result(state=State.CRIT, summary="Peer absent or heartbeat expired")
        return
    age = int(_age(stamp, float("inf")))
    yield Result(state=State.OK, summary=f"Age {age} s, {memory} MB, {events} events, {packets} packets, "
                 f"active TCP/UDP/ICMP {tcp}/{udp}/{icmp}")
    for name, value in (("heartbeat_age", age), ("memory_mb", memory), ("events", events),
                        ("tcp", tcp), ("udp", udp), ("icmp", icmp), ("packets", packets)):
        yield Metric("zeek_monitor_" + name, value)


def _capture(row, params, section):
    stamp, packets, dropped, has_lag, lag = row
    _integer(stamp, packets, dropped)
    _binary(has_lag)
    if _stale(stamp, params["heartbeat"]):
        yield Result(state=State.CRIT, summary="Capture absent or heartbeat expired")
        return
    if packets + dropped:
        percent = 100 * dropped / (packets + dropped)
        yield Result(state=_severity(percent * 100, params, "drops"),
                     summary=f"{packets} processed, {dropped} drops ({percent:.3f}%)")
        yield Metric("zeek_monitor_drop_pct", percent,
                     levels=(params["drops_warn"] / 100, params["drops_crit"] / 100))
    else:
        yield Result(state=State.OK, summary="Idle interval, no drop ratio available")
    yield Metric("zeek_monitor_dropped", dropped)
    yield Metric("zeek_monitor_processed", packets)
    if has_lag:
        yield Result(state=_severity(lag * 1000, params, "lag"), summary=f"Lag {lag:.3f} s")
        yield Metric("zeek_monitor_lag", lag, levels=(params["lag_warn"] / 1000, params["lag_crit"] / 1000))


def _process(row, params, section):
    stamp, rss, fds, ready, cpu = row
    _integer(stamp, rss, fds)
    _binary(ready)
    if _stale(stamp, params["process_age"]):
        yield Result(state=State.CRIT, summary="Telemetry absent or expired")
        return
    if ready:
        yield Result(state=_severity(cpu, params, "cpu"), summary=f"CPU {cpu:.1f}% of one core")
        yield Metric("zeek_monitor_cpu", cpu, levels=(params["cpu_warn"], params["cpu_crit"]))
    else:
        yield Result(state=State.UNKNOWN, summary="CPU rate needs two samples since process start")
    yield Result(state=State.OK, summary=f"RSS {rss / 1048576:.1f} MiB, {fds} open descriptors")
    yield Metric("zeek_monitor_rss", rss)
    yield Metric("zeek_monitor_fds", fds)


def _loss(row, params, section):
    stamp, acks, gaps, percent = row
    _integer(stamp, acks, gaps)
    if _stale(stamp, params["loss_age"]):
        yield Result(state=State.CRIT, summary="TCP sample absent or expired")
        return
    if acks < params["min_acks"]:
        yield Result(state=State.UNKNOWN, summary=f"Only {acks} TCP acknowledgments, insufficient evidence")
    else:
        if not math.isclose(percent, 100 * gaps / acks, abs_tol=0.00001):
            raise ValueError
        yield Result(state=_severity(percent * 100, params, "tcp"),
                     summary=f"Estimated TCP loss {percent:.2f}%, {gaps} gaps in {acks} ACKs")
        yield Metric("zeek_monitor_tcp_loss", percent,
                     levels=(params["tcp_warn"] / 100, params["tcp_crit"] / 100))
    yield Metric("zeek_monitor_acks", acks)
    yield Metric("zeek_monitor_gaps", gaps)


def _log(row, params, section):
    stamp, size, required = row
    _integer(stamp, size)
    _binary(required)
    if not stamp or (required and not size):
        yield Result(state=State.CRIT, summary="Required log missing or empty")
        return
    age = int(_age(stamp, float("inf")))
    state = _severity(age, params, "log") if required else State.OK
    yield Result(state=state, summary=f"{size} bytes, last write {age} s ago" +
                 (" (required)" if required else " (activity only)"))
    yield Metric("zeek_monitor_log_bytes", size)
    yield Metric("zeek_monitor_log_age", age,
                 levels=(params["log_warn"], params["log_crit"]) if required else None)


def discover_zeek_monitor_inventory(section):
    """Keep a diagnostic service even if all sources fail."""
    yield Service()


def check_zeek_monitor_inventory(params, section):
    """Zeek process and capture coverage."""
    yield from _evaluate(section, params, "cluster", "-", _inventory)


check_plugin_zeek_monitor_inventory = CheckPlugin(
    name="zeek_monitor_inventory", sections=["zeek_monitor"], service_name="Zeek inventory",
    discovery_function=discover_zeek_monitor_inventory, check_function=check_zeek_monitor_inventory,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)


def discover_zeek_monitor_peer(section):
    """Discover observed and explicitly expected items."""
    for item in sorted(section.get("tables", {}).get("peers") or {}):
        yield Service(item=item)


def check_zeek_monitor_peer(item, params, section):
    """Zeek heartbeat, memory and active connections."""
    yield from _evaluate(section, params, "peers", item, _peer)


check_plugin_zeek_monitor_peer = CheckPlugin(
    name="zeek_monitor_peer", sections=["zeek_monitor"], service_name="Zeek peer %s",
    discovery_function=discover_zeek_monitor_peer, check_function=check_zeek_monitor_peer,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)


def discover_zeek_monitor_capture(section):
    """Discover observed and explicitly expected items."""
    for item in sorted(section.get("tables", {}).get("captures") or {}):
        yield Service(item=item)


def check_zeek_monitor_capture(item, params, section):
    """Zeek live capture drops and lag."""
    yield from _evaluate(section, params, "captures", item, _capture)


check_plugin_zeek_monitor_capture = CheckPlugin(
    name="zeek_monitor_capture", sections=["zeek_monitor"], service_name="Zeek capture %s",
    discovery_function=discover_zeek_monitor_capture, check_function=check_zeek_monitor_capture,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)


def discover_zeek_monitor_process(section):
    """Discover observed and explicitly expected items."""
    for item in sorted(section.get("tables", {}).get("processes") or {}):
        yield Service(item=item)


def check_zeek_monitor_process(item, params, section):
    """Zeek operating system process telemetry."""
    yield from _evaluate(section, params, "processes", item, _process)


check_plugin_zeek_monitor_process = CheckPlugin(
    name="zeek_monitor_process", sections=["zeek_monitor"], service_name="Zeek process %s",
    discovery_function=discover_zeek_monitor_process, check_function=check_zeek_monitor_process,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)


def discover_zeek_monitor_loss(section):
    """Discover observed and explicitly expected items."""
    for item in sorted(section.get("tables", {}).get("loss") or {}):
        yield Service(item=item)


def check_zeek_monitor_loss(item, params, section):
    """Zeek estimated TCP capture loss."""
    yield from _evaluate(section, params, "loss", item, _loss)


check_plugin_zeek_monitor_loss = CheckPlugin(
    name="zeek_monitor_loss", sections=["zeek_monitor"], service_name="Zeek TCP loss %s",
    discovery_function=discover_zeek_monitor_loss, check_function=check_zeek_monitor_loss,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)


def discover_zeek_monitor_log(section):
    """Discover observed and explicitly expected items."""
    for item in sorted(section.get("tables", {}).get("logs") or {}):
        yield Service(item=item)


def check_zeek_monitor_log(item, params, section):
    """Zeek log stream activity."""
    yield from _evaluate(section, params, "logs", item, _log)


check_plugin_zeek_monitor_log = CheckPlugin(
    name="zeek_monitor_log", sections=["zeek_monitor"], service_name="Zeek log %s",
    discovery_function=discover_zeek_monitor_log, check_function=check_zeek_monitor_log,
    check_ruleset_name="zeek_monitor", check_default_parameters=DEFAULTS,
)
