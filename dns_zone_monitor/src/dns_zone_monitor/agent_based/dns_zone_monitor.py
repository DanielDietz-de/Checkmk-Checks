"""Discover DNS collection, change, replication and resolution services and inventory."""

import json
import time

from cmk.agent_based.v2 import AgentSection, CheckPlugin, InventoryPlugin, Metric, Result, Service, State, TableRow


def parse_dns_zone_monitor(string_table):
    """Reject malformed or duplicate zone payloads rather than silently accepting them."""
    result = {}
    for row in string_table:
        if len(row) != 1 or len(row[0]) > 20 * 1024 * 1024:
            raise ValueError("Invalid DNS zone section")
        data = json.loads(row[0])
        zone = data["zone"]
        if not isinstance(zone, str) or zone in result or type(data["ok"]) is not bool:
            raise ValueError("Duplicate or invalid DNS zone section")
        result[zone] = data
    return result


def discover_dns_zone_monitor(section):
    """Keep services discoverable even when the initial collection fails."""
    for zone in section:
        for kind in ("Collection", "Integrity", "Changes", "Replication", "Resolution"):
            yield Service(item=f"{zone} {kind}")


def check_dns_zone_monitor(item, section):
    """Make failed or stale collection explicit in every dependent service."""
    zone, kind = item.rsplit(" ", 1)
    data = section.get(zone)
    if not data or not data["ok"]:
        yield Result(state=State.CRIT if kind == "Collection" else State.UNKNOWN,
                     summary=(data or {}).get("error", "Zone missing from collector"))
        return
    age = time.time() - data["observed_at"]
    if not -5 <= age <= 300:
        yield Result(state=State.CRIT if kind == "Collection" else State.UNKNOWN, summary="Stale zone observation")
        return
    if kind in ("Collection", "Integrity"):
        yield Result(state=State.OK, summary=f"{len(data['records'])} resource records; SHA-256 {data['hash']}")
        yield Metric("dns_zone_records", len(data["records"]))
        return
    status = data[kind.lower()]
    yield Result(state=State(status["state"]), summary=status["summary"])
    for detail in status.get("details", []):
        yield Result(state=State.OK, notice=detail)
    if kind == "Changes":
        yield Metric("dns_zone_changed_rrsets", status["count"])
    elif kind == "Resolution":
        yield Metric("dns_zone_queries", status["checked"])


def inventory_dns_zone_monitor(section):
    """Expose the current complete primary snapshot in Checkmk HW/SW inventory."""
    for zone, data in section.items():
        if not data["ok"] or not -5 <= time.time() - data["observed_at"] <= 300:
            continue
        for owner, kind, ttl, wire, display in data["records"]:
            yield TableRow(path=["networking", "dns_zone_records"],
                           key_columns={"zone": zone, "owner": owner, "type": kind, "rdata_wire": wire},
                           inventory_columns={"ttl": ttl, "rdata": display})


agent_section_dns_zone_monitor = AgentSection(name="dns_zone_monitor", parse_function=parse_dns_zone_monitor)
check_plugin_dns_zone_monitor = CheckPlugin(name="dns_zone_monitor", service_name="DNS Zone %s",
    discovery_function=discover_dns_zone_monitor, check_function=check_dns_zone_monitor)
inventory_plugin_dns_zone_monitor = InventoryPlugin(name="dns_zone_monitor", inventory_function=inventory_dns_zone_monitor)
