"""Independent authoritative probing and persistent evidence for external zones.

Complete census, approved reference, parent delegation and public DNS answers
are independent evidence streams. Transfer failures never gate direct checks.
Partial discovery can become an explicitly approved partial reference, never a complete zone inventory.
"""

from __future__ import annotations

import ipaddress
import secrets
import time

import dns.exception
import dns.name
import dns.query
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype

import dns_zone_core as core
from dns_zone_delegation import discover_delegation, transport_allowed
from dns_zone_probe import probe_baseline
from dns_zone_discovery import discover_records

MAX_TARGETS = 64
MAX_PENDING = 20000
MAX_CENSUS_SOURCES = 64
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024


def status(state: int, summary: str, details=None, **extra) -> dict:
    """Construct a bounded Checkmk status without exposing secret exceptions."""
    return {"state": state, "summary": summary[:8192],
            "details": [str(line)[:8192] for line in (details or [])[:core.MAX_DETAIL]],
            **extra}


def combine(states) -> int:
    """Retain a proven critical finding when other evidence is unavailable."""
    levels = set(states)
    if 2 in levels:
        return 2
    if 3 in levels:
        return 3
    return 1 if 1 in levels else 0


def canonical_delegation(observation: dict) -> dict:
    """Exclude timestamps and reporting fields from approved DNS identities."""
    return {
        "ns": sorted(set(observation["ns"])),
        "ds": sorted(set(observation["ds"])),
        "glue": {name: sorted(set(values)) for name, values in sorted(observation["glue"].items())},
        "addresses": {name: sorted(set(values)) for name, values in sorted(observation["addresses"].items())},
    }


def delegation_status(state: dict, observation: dict, now: int) -> dict:
    """Track parent changes independently; incomplete evidence cannot approve."""
    approved = state.get("approved_delegation")
    state["delegation_last_complete"] = bool(observation.get("ok") and observation.get("complete"))
    if not state["delegation_last_complete"]:
        # A failed DS lookup must not suppress a positively observed NS takeover.
        # Missing values only prove removal when that field was fully observed.
        proven = []
        if approved and observation.get("ok"):
            data = canonical_delegation(observation)
            for field, complete_flag in (("ns", "ns_complete"), ("ds", "ds_complete")):
                old_values, new_values = set(approved["data"][field]), set(data[field])
                if ((observation.get(complete_flag) and old_values != new_values) or
                        new_values - old_values):
                    proven.append(field + ": " + core.encoded(approved["data"][field]).decode() +
                                  " -> " + core.encoded(data[field]).decode())
            for field in ("glue", "addresses"):
                old_values = approved["data"][field]
                new_values = data[field]
                added = any(set(ips) - set(old_values.get(name, [])) for name, ips in new_values.items())
                removed = field == "glue" and observation.get("ns_complete") and old_values != new_values
                if added or removed:
                    proven.append(field + ": observed unapproved values " + core.encoded(new_values).decode())
        if proven:
            pending = status(2, "Unapproved parent delegation data observed; some checks remain incomplete", proven)
            if pending != state.get("delegation_pending"):
                core.history_event(state, {"at": now, "event": "partial-delegation-change", "details": proven})
            state["delegation_pending"] = pending
        previous = state.get("delegation_pending")
        return status(2 if previous else 3,
                      "Delegation mismatch remains unresolved" if previous else
                      "Public parent delegation could not be completely checked",
                      ([previous["summary"]] if previous else []) + observation.get("details", []) +
                      ([observation["error"]] if observation.get("error") else []))
    data = canonical_delegation(observation)
    identity = core.digest(data)
    prior = state.get("delegation_candidate") or {}
    token = prior.get("ui_token") if prior.get("hash") == identity else None
    state["delegation_candidate"] = {"hash": identity, "data": data, "observed_at": now,
                                     "ui_token": token or secrets.token_hex(32)}
    if state.get("delegation_observation_hash") != identity:
        core.history_event(state, {"at": now, "event": "delegation-observation",
                                 "from": state.get("delegation_observation_hash"),
                                 "to": identity, "data": data})
        state["delegation_observation_hash"] = identity
    if not approved:
        return status(1, "Parent NS/DS/glue reference requires separate approval",
                      ["Candidate SHA-256 " + identity])
    if approved["hash"] == identity:
        state.pop("delegation_pending", None)
        return status(0, "Parent delegation and nameserver addresses match approved reference")
    details = []
    for field in ("ns", "ds", "glue", "addresses"):
        if approved["data"][field] != data[field]:
            details.append(field + ": " + core.encoded(approved["data"][field]).decode() +
                           " -> " + core.encoded(data[field]).decode())
    pending = status(2, "Unapproved parent delegation or nameserver address change", details)
    state["delegation_pending"] = pending
    return pending


def reference_addresses(zone: str, records: list) -> dict[str, list[str]]:
    """Reuse only apex-NS addresses already present in the approved zone file."""
    apex_ns = set()
    for owner, kind, _, wire, _ in records:
        if kind == "NS" and owner == zone:
            data = dns.rdata.from_wire(dns.rdataclass.IN, dns.rdatatype.NS,
                                       bytes.fromhex(wire), 0, len(wire) // 2)
            apex_ns.add(data.target.canonicalize().to_text())
    addresses = {}
    for owner, kind, _, wire, _ in records:
        if owner in apex_ns and kind in ("A", "AAAA"):
            addresses.setdefault(owner, []).append(str(ipaddress.ip_address(bytes.fromhex(wire))))
    return addresses


def reference_targets(zone: str, records: list) -> list[str]:
    """Flatten the approved in-zone NS address map."""
    return [ip for group in reference_addresses(zone, records).values() for ip in group]


def targets(config: dict, approved: dict | None, approved_delegation: dict | None,
            observation: dict) -> tuple[list[str], bool]:
    """Query old, pinned and newly delegated endpoints together; never replace."""
    values = list(config["query_servers"])
    values += [source[5:] for source in config["sources"] if source.startswith("axfr:")]
    if approved_delegation:
        values += [ip for addresses in approved_delegation["data"]["addresses"].values() for ip in addresses]
    reference = reference_addresses(config["zone"], approved["records"]) if approved else {}
    values += [ip for group in reference.values() for ip in group]
    values += [ip for addresses in observation.get("addresses", {}).values() for ip in addresses]
    unique = list(dict.fromkeys(str(ipaddress.ip_address(value)) for value in values))
    policy = config["transport_policy"]
    selected = [ip for ip in unique if transport_allowed(ip, policy)]
    excluded = [ip for ip in unique if ip not in selected]
    # Keep both the approved and observed NS identities, including v6-only
    # names that would otherwise silently disappear in IPv4 mode.
    missing = set()
    for data in (observation, (approved_delegation or {}).get("data", {}), {"addresses": reference}):
        for name, addresses in data.get("addresses", {}).items():
            if addresses and not any(transport_allowed(ip, policy) for ip in addresses):
                missing.add(name)
    return selected[:MAX_TARGETS], len(selected) <= MAX_TARGETS, excluded, sorted(missing)


def best_effort(probe, delegation):
    """Discount only whole-endpoint network outages with verified redundant answers.

    Unmapped pins, partially failed endpoints, invalid answers and exhausted
    budgets stay visible. A shared IP must have redundancy for every NS name.
    """
    servers = probe["server_results"]
    if (not delegation.get("complete") or not servers or not probe["expected"]
            or probe.get("output_limited") or len(probe["observations"]) != probe["expected"]):
        return []
    per_server = probe["expected"] // len(servers)
    errors = {}
    for answer in probe["observations"]:
        if answer.get("transport_error"):
            ip = answer["server"]
            errors[ip] = errors.get(ip, 0) + 1
    healthy = {ip for ip, stats in servers.items() if stats["checked"] == per_server}
    groups = delegation["addresses"].values()
    tolerated = []
    for ip, count in errors.items():
        owners = [group for group in groups if ip in group]
        if count == per_server and owners and all(
            any(peer in healthy and (":" in peer) != (":" in ip) for peer in group)
            for group in owners
        ):
            tolerated.append(ip)
    if tolerated:
        probe["expected"] -= len(tolerated) * per_server
        probe["complete"] = probe["checked"] == probe["expected"]
    return sorted(tolerated)


def change_records(before: list, after: list, owner: str, kind: str) -> dict:
    """Keep the original RRset identity when an answer substitutes a CNAME."""
    return {"owner": owner, "type": kind,
            "before_types": sorted({row[1] for row in before}),
            "after_types": sorted({row[1] for row in after}),
            "before": [[row[2], row[3], row[4]] for row in before],
            "after": [[row[2], row[3], row[4]] for row in after]}


def apply_probes(state: dict, probe: dict, config: dict, now: int, approved: dict) -> dict:
    """Retain unresolved changes, with bounded evidence and an explicit overflow."""
    pending = state.setdefault("probe_findings", {})
    if not isinstance(pending, dict) or len(pending) > MAX_PENDING:
        raise ValueError("Invalid pending DNS findings")
    pending_bytes = sum(len(core.encoded(value)) for value in pending.values())
    live_levels = []
    if probe.get("overflow_changed_count", 0):
        state["probe_overflow"] = {
            "at": now, "state": 2,
            "summary": f"{probe['overflow_changed_count']} proven DNS differences exceeded transport-result detail limits",
            "samples": probe.get("overflow_changes", [])[:core.MAX_DETAIL],
            "requires_complete_reference": state.get("probe_overflow", {}).get("requires_complete_reference", False),
        }
        live_levels.append(2)
    matches = set()
    for result in probe["observations"]:
        key = core.digest([result["server"], result["owner"], result["type"]])
        outcome = result["outcome"]
        if outcome == "error":
            continue
        if outcome == "match":
            matches.add((result["server"], result["owner"], result["type"]))
            if key in pending:
                previous = pending.pop(key)
                pending_bytes -= len(core.encoded(previous))
                core.history_event(state, {"at": now, "event": "query-restored", "finding": previous})
            continue
        change = change_records(result["before"], result["after"], result["owner"], result["type"])
        level = core.severity(change, config)
        live_levels.append(level)
        value = {"server": result["server"], "change": change, "last_seen": now}
        previous = pending.get(key)
        new_bytes = len(core.encoded(value))
        previous_bytes = len(core.encoded(previous)) if previous else 0
        if ((key not in pending and len(pending) >= MAX_PENDING) or
                pending_bytes - previous_bytes + new_bytes > MAX_EVIDENCE_BYTES):
            state["probe_overflow"] = {"at": now, "state": max(level, state.get("probe_overflow", {}).get("state", 0)),
                                       "summary": "Some unresolved DNS differences exceed the retained evidence bound",
                                       "requires_complete_reference": state.get("probe_overflow", {}).get("requires_complete_reference", False)}
            continue
        if previous is None or previous["change"] != change:
            core.history_event(state, {"at": now, "event": "query-change", **value})
        pending[key] = value
        pending_bytes += new_bytes - previous_bytes
    # Fresh direct proof can clear known RRset changes at that same AXFR endpoint.
    # Unknown names/types remain until a complete census proves their removal.
    for source, item in list(state.get("snapshot_findings", {}).items()):
        if not source.startswith("axfr:"):
            continue
        remaining = [change for change in item["changes"]
                     if (source[5:], change["owner"], change["type"]) not in matches]
        if len(remaining) != len(item["changes"]):
            item["total_count"] = item.get("total_count", len(item["changes"])) - (len(item["changes"]) - len(remaining))
            item["changes"] = remaining
            item["hash"] = core.digest(remaining)
            if not remaining and not item.get("overflow"):
                state["snapshot_findings"].pop(source)
    if (not probe.get("restricted") and probe["complete"] and probe["expected"] and not any(live_levels)
            and not state.get("probe_overflow", {}).get("requires_complete_reference")):
        state.pop("probe_overflow", None)
    levels = [core.severity(item["change"], config) for item in pending.values()] + live_levels
    details = []
    for item in sorted(pending.values(),
                       key=lambda item: (-core.severity(item["change"], config),
                                         item["server"], item["change"]["owner"], item["change"]["type"]))[:core.MAX_DETAIL]:
        change = item["change"]
        before = core.encoded(change["before"]).decode()
        after = core.encoded(change["after"]).decode()
        details.append(f"{item['server']}: {change['owner']} {change['type']}: "
                       f"{before[:1500]} -> {after[:1500]}; last observed {item['last_seen']}")
    if state.get("probe_overflow"):
        levels.append(combine([state["probe_overflow"]["state"], 3]))
        details.append(state["probe_overflow"]["summary"])
    incomplete = not probe["complete"] or probe["checked"] < probe["expected"]
    level = combine(levels + ([3] if incomplete else []))
    if not probe["expected"]:
        level = combine(levels + [3])
    return status(level, f"{probe['checked']}/{probe['expected']} approved RRset answers compared; "
                         f"{sum(core.severity(item['change'], config) > 0 for item in pending.values())} retained unapproved differences",
                  details, checked=probe["checked"])


def remember_disagreement(state, kind, endpoints):
    """Bound the union of participants until each has been rechecked."""
    key = kind + "_mismatch_endpoints"
    if key not in state and kind + "_mismatch_since" in state:
        return  # Pre-upgrade timers lack endpoint evidence.
    involved = set(state.get(key, ())) | set(endpoints)
    state[key] = sorted(involved) if len(involved) <= MAX_TARGETS else ["untracked"]


def probe_replication(state: dict, probe: dict, config: dict, now: int) -> dict:
    """Compare actual public answers across targets, independently of the baseline."""
    by_rrset = {}
    for observation in probe["observations"]:
        if observation["outcome"] != "error":
            by_rrset.setdefault((observation["owner"], observation["type"]), []).append(
                (observation["server"], core.digest(observation["after"])))
    differing = [key for key, values in by_rrset.items() if len({value[1] for value in values}) > 1]
    if differing:
        remember_disagreement(state, "query", (ip for key in differing for ip, _ in by_rrset[key]))
        since = state.setdefault("query_mismatch_since", now)
        level = 1 if now - since < config["replication_grace"] else 2
        return status(level, f"{len(differing)} known RRsets differ between authoritative endpoints",
                      [f"{owner} {kind}" for owner, kind in differing[:core.MAX_DETAIL]])
    if not probe["complete"]:
        return status(3, "Replication cannot be fully assessed because some queries failed or were not run")
    verified = {ip for ip, stats in probe["server_results"].items() if stats["checked"]}
    prior = state.get("query_mismatch_endpoints")
    if "query_mismatch_since" in state and (
            (prior is None and probe.get("restricted")) or (prior and not verified.issuperset(prior))):
        return status(3, "Earlier endpoint disagreement cannot be rechecked across all transports")
    state.pop("query_mismatch_since", None)
    state.pop("query_mismatch_endpoints", None)
    if len(verified) < 2:
        return status(1, "Only one authoritative endpoint; cross-server consistency not tested")
    return status(0, "All queried authoritative endpoints agree on known RRsets")


def census_replication(state: dict, census: dict, complete: bool, config: dict, now: int) -> dict | None:
    """Apply grace to observed AXFR disagreement; partial agreement cannot clear it."""
    public = {source: snapshot["hash"] for source, snapshot in census.items()
              if source.startswith("axfr:")}
    if len(set(public.values())) > 1:
        # Keep a separate clock: unavailable transfers are not disagreement, and
        # agreeing known RRsets cannot resolve differences at unknown owner names.
        remember_disagreement(state, "census", public)
        since = state.setdefault("census_mismatch_since", now)
        level = 1 if now - since < config["replication_grace"] else 2
        details = [f"{source}: SHA-256 {identity}" for source, identity in sorted(public.items())]
        if not complete:
            details.append("Some authoritative endpoints have no complete live snapshot")
        return status(level, "Complete authoritative zone snapshots disagree", details)
    if complete and set(public).issuperset(state.get("census_mismatch_endpoints", [])):
        state.pop("census_mismatch_since", None)
        state.pop("census_mismatch_endpoints", None)
    elif "census_mismatch_since" in state:
        return status(3, "Earlier full-zone replication disagreement cannot be completely rechecked",
                      ["Incomplete AXFR collection preserves the original disagreement timer"])
    return None


def collect_census(root, config: dict, servers: list[str]) -> tuple[dict, list[str], list[str]]:
    """Use a separate budget after direct checks; exports are not public evidence."""
    explicit = config["sources"]
    policy = config["transfer_policy"]
    enabled = policy != "disabled"
    requested = [s for s in explicit if s.startswith("file:") or
                 (enabled and transport_allowed(s[5:], config["transport_policy"]))]
    if enabled and not explicit:
        requested = ["axfr:" + server for server in servers[:8]]
    omitted = enabled and not explicit and len(servers) > 8
    deadline = time.monotonic() + config["collect_budget"]
    successful = {}
    failures = []
    unavailable = []
    if policy == "required":
        failures.extend(s + " excluded by transport policy" for s in explicit if s not in requested)
    for source in requested:
        try:
            if time.monotonic() >= deadline:
                raise ValueError("Zone census time budget exhausted")
            successful[source] = core.collect(source, config["zone"], root,
                                              config.get("key") if source in explicit else None,
                                              config["export_max_age"], deadline)
        except (dns.exception.DNSException, OSError, EOFError, ValueError, KeyError, TypeError) as exc:
            # Missing key files, invalid signatures and malformed zone data are
            # never optional. Treat an explicit unsigned refusal as expected.
            refused = isinstance(exc, dns.query.TransferError) and exc.rcode == dns.rcode.REFUSED
            if (source.startswith("axfr:") and not (source in explicit and config.get("key"))
                    and (refused or isinstance(exc, (ConnectionError, TimeoutError, dns.exception.Timeout)))):
                unavailable.append(source)
            else:
                failures.append(source)
    if omitted:
        failures.append("additional endpoints not transferred (per-zone transfer bound)")
    return successful, failures, requested, unavailable


def collection_status(policy, census, failures, requested, unavailable, consistent):
    """Optional refusal must not mask source errors or disagreement."""
    if policy == "required" and (failures or unavailable or not consistent):
        return status(2, "Required zone transfers incomplete or inconsistent", failures + unavailable)
    if failures or (unavailable and policy != "optional"):
        return status(1, f"Complete census unavailable ({len(failures)+len(unavailable)} issues); "
                      "independent baseline checks remain active", failures + unavailable)
    if census and not consistent:
        return status(1, "Complete snapshots collected but sources disagree")
    if policy == "disabled":
        return status(0, f"AXFR disabled by policy; {len(census)} local snapshots collected")
    if not requested:
        return status(1, "No complete census source configured or discovered")
    if unavailable:
        return status(0, f"Optional AXFR unavailable on {len(unavailable)} endpoints; "
                      f"{len(census)} complete snapshots collected", unavailable)
    return status(0, f"{len(census)} complete zone snapshots collected")


def census_changes(state: dict, census: dict, approved: dict | None, config: dict, now: int) -> None:
    """Keep complete-census findings within a bound and expose any lost detail."""
    if not approved:
        return
    pending = state.setdefault("snapshot_findings", {})
    for source, snapshot in census.items():
        changes = core.diff(approved["records"], snapshot["records"])
        old = pending.get(source, {}).get("hash")
        identity = core.digest(changes)
        if not changes:
            pending.pop(source, None)
            continue
        if source not in pending and len(pending) >= MAX_CENSUS_SOURCES:
            level = max((core.severity(change, config) for change in changes), default=0)
            state["census_overflow"] = {
                "state": max(level, state.get("census_overflow", {}).get("state", 0)),
                "at": now, "source": source, "hash": identity,
                "summary": "Additional complete-census sources exceed retained evidence cardinality",
            }
            continue
        remaining_bytes = max(0, MAX_EVIDENCE_BYTES - sum(
            len(core.encoded(value)) for key, value in pending.items() if key != source))
        retained = []
        size = 0
        for change in changes:
            cost = len(core.encoded(change))
            if size + cost > remaining_bytes:
                break
            retained.append(change)
            size += cost
        entry = {"hash": identity, "changes": retained, "total_count": len(changes),
                 "last_seen": now, "overflow": len(retained) < len(changes),
                 "observed_state": max((core.severity(change, config) for change in changes), default=0)}
        if old != identity:
            core.history_event(state, {"at": now, "event": "census-change",
                                      "source": source, **entry})
        pending[source] = entry


def aggregate_changes(state: dict, config: dict, direct: dict, approved: dict | None) -> dict:
    """Combine independent complete-census and known-RRset change evidence."""
    if not approved:
        return status(3, "No approved local DNS baseline; changes cannot be assessed", count=0)
    snapshot_changes = [change for source in state.get("snapshot_findings", {}).values()
                        for change in source["changes"]]
    pending = state.get("probe_findings", {})
    levels = [core.severity(change, config) for change in snapshot_changes]
    levels += [core.severity(item["change"], config) for item in pending.values()]
    overflows = [item for item in state.get("snapshot_findings", {}).values() if item.get("overflow")]
    levels += [item["observed_state"] if item["observed_state"] else 3 for item in overflows]
    if state.get("census_overflow"):
        levels.append(state["census_overflow"]["state"] or 3)
    count = sum(item.get("total_count", len(item["changes"])) for item in state.get("snapshot_findings", {}).values()) + len(pending)
    details = list(direct.get("details", []))
    if state.get("census_overflow"):
        details.append(state["census_overflow"]["summary"])
    if overflows:
        details.append("Some complete-census differences exceed retained detail limits; content hashes and severity retained")
    for source, item in state.get("snapshot_findings", {}).items():
        for change in item["changes"][:3]:
            details.append(f"{source}: {change['owner']} {change['type']}: "
                           f"{core.encoded(change['before']).decode()[:1500]} -> "
                           f"{core.encoded(change['after']).decode()[:1500]}")
    scope = "partial baseline; outside-reference RRsets are unreviewed, not proven new" if approved.get("completeness") == "partial" else "baseline"
    return status(combine(levels + [direct["state"]]),
                  f"{count} observed RRset differences against approved {scope} "
                  "(source-specific counts; unresolved observations retained)",
                  details, count=count)


def stage_discovery(root, state, config, servers, census, now):
    """Prepare a frozen candidate, never replace an existing approved reference.

    An explicit new request allows refresh after approval. Trusted file imports
    have priority, then mutually consistent complete transfers, then discovery.
    Failed restaging preserves the previous candidate; it never creates an empty one.
    """
    approved = state["approved"]
    request = config.get("discovery_request")
    explicit = bool(request and request != state.get("last_discovery_request"))
    if not explicit and (approved or state.get("approval_candidate") or not config["initial_discovery"]):
        return None
    try:
        if explicit and config.get("reference_file"):
            candidate = core.read_reference(root, config["zone"], config["reference_file"])
        elif census and len({item["hash"] for item in census.values()}) == 1:
            candidate = dict(next(iter(census.values())), completeness="complete",
                             provenance="complete-census:" + ",".join(sorted(census)))
        elif approved and approved.get("completeness", "complete") == "complete":
            return "A complete approved reference cannot be replaced by partial discovery; import a complete zone"
        elif servers:
            candidate, report = discover_records(config["zone"], servers, config,
                                                 approved["records"] if approved else ())
            state["discovery_report"] = report
            if candidate is None:
                if report.get("unverified_previous_pairs"):
                    return "Discovery did not conclusively recheck every previously monitored RRset; no replacement candidate created"
                return "Discovery could not establish consistent apex SOA and NS; no candidate created"
        else:
            return "No authoritative query endpoints for initial discovery"
        # A partial candidate must not replace a complete trusted reference.
        if approved and approved.get("completeness", "complete") == "complete" and candidate["completeness"] == "partial":
            return "A complete approved reference cannot be replaced by partial discovery; import a complete zone"
        core.put_candidate(state, candidate, int(time.time()))
        if explicit:
            state["last_discovery_request"] = request
        return None
    except (dns.exception.DNSException, OSError, EOFError, ValueError, KeyError, TypeError):
        return "Candidate discovery/import failed; the prior reference and candidate remain unchanged"


def baseline_status(state, error, now):
    """Expose the frozen reference and exact one-time approval code in Checkmk."""
    approved = state.get("approved")
    candidate = state.get("approval_candidate")
    partial = bool(approved and approved.get("completeness") == "partial")
    level = 1 if partial else (0 if approved else 3)
    details = []
    summary = ("Approved " + ("PARTIAL" if partial else "complete") +
               f" local baseline: {len(approved['records'])} records") if approved else "No approved local DNS baseline"
    if approved:
        details.extend(["SHA-256 " + approved["hash"],
                        "Provenance: " + approved.get("provenance", "previous complete-zone approval")])
    if partial:
        details.append("Only discovered RRsets are in the approved reference; unknown names and types remain outside it")
    if candidate:
        scope = candidate.get("completeness", "complete").upper()
        summary += f"; {scope} candidate awaiting review ({len(candidate['records'])} records)"
        level = 1 if approved else 3
        details.extend([f"Candidate scope: {scope}; staged epoch {candidate['staged_at']}",
                        "Candidate SHA-256 " + candidate["hash"],
                        "Candidate provenance: " + candidate.get("provenance", "complete zone")])
        if candidate.get("discovery"):
            details.append("Discovery evidence: " + core.encoded(candidate["discovery"]).decode())
            if candidate["discovery"].get("conflicting_pairs"):
                level = 2
                details.insert(0, "Disputed authoritative answers: resolve disagreement or import a trusted complete reference before approval")
        if candidate.get("ui_token") and 0 <= now-candidate["staged_at"] <= core.UI_APPROVAL_MAX_AGE:
            details.append("Setup approval code: " + candidate["ui_token"])
            details.append("Review the candidate records in HW/SW inventory, then paste the code into this zone's Setup rule and activate changes")
        else:
            details.append("Candidate approval code expired or absent; stage a new candidate via a new discovery request ID")
    elif not approved:
        details.append("Enable initial discovery or stage a trusted zone export")
    if error and state.get("discovery_report"):
        details.append("Latest discovery evidence: " + core.encoded(state["discovery_report"]).decode())
    if error:
        level = 2 if level == 2 else (1 if approved else 3)
        details.insert(0, error)
    return status(level, summary, details)


def candidate_payload(state):
    """Publish a separately labelled immutable candidate for inventory review."""
    item = state.get("approval_candidate")
    if not item:
        return None
    return {key: item[key] for key in ("hash", "records", "staged_at", "completeness", "provenance", "ui_token")
            if key in item}


def poll_external(root, host: str, config: dict) -> dict:
    """Continue baseline checks without HTTP APIs, AXFR, fresh files or discovery."""
    zone = config["zone"]
    try:
        with core.locked_state(root, host, zone) as (path, state):
            now = int(time.time())
            candidate = state.get("approval_candidate")
            if candidate and not candidate.get("ui_token"):
                candidate["ui_token"] = secrets.token_hex(32)
                candidate.setdefault("completeness", "complete")
            request = config.get("discovery_request")
            refreshing = bool(request and request != state.get("last_discovery_request"))
            approval_error = ("Finish staging the requested candidate before approving it"
                              if refreshing and config.get("baseline_approval") and
                              config["baseline_approval"] != state.get("baseline_ui_consumed")
                              else core.apply_setup_baseline(state, config, now))
            approved = state["approved"]
            if config["discover_authorities"]:
                # Discovery cannot consume the separately allocated direct-query budget.
                delegation = discover_delegation(
                    zone, time.monotonic() + min(15.0, config["query_budget"]),
                    query_timeout=config["query_timeout"], transport_policy=config["transport_policy"])
                delegation_result = delegation_status(state, delegation, now)
                delegation_error = core.apply_setup_delegation(state, config, int(time.time()))
                if not delegation_error and state.get("approved_delegation", {}).get("hash") == state.get("delegation_candidate", {}).get("hash") and state.get("delegation_last_complete"):
                    delegation_result = status(0, "Parent delegation and nameserver addresses match approved reference")
                if delegation_error:
                    delegation_result["details"].insert(0, delegation_error)
                    if delegation_result["state"] == 0:
                        delegation_result["state"] = 1
                delegation_candidate = state.get("delegation_candidate")
                if delegation_candidate and state.get("delegation_last_complete") and state.get("approved_delegation", {}).get("hash") != delegation_candidate["hash"]:
                    delegation_result["details"].insert(0, "Setup delegation approval code: " + delegation_candidate["ui_token"])
                    delegation_result["details"].insert(1, "Review parent NS, DS, glue and addresses in HW/SW inventory before approval")
            else:
                delegation = {"ok": False, "complete": False, "addresses": {}}
                state["delegation_last_complete"] = False
                delegation_result = status(1, "Public delegation discovery disabled; only pinned/reference targets checked")
            servers, targets_complete, excluded, missing = targets(
                config, approved, state.get("approved_delegation"), delegation)
            transport = config["transport_policy"]
            transfer = config["transfer_policy"]
            tolerated = []
            empty_probe = {"checked": 0, "expected": 0, "complete": False, "observations": [],
                           "failures": 0, "excluded": [], "server_results": {}}
            if approved and servers:
                probe = probe_baseline(
                    zone, approved["records"], servers,
                    deadline=time.monotonic() + config["query_budget"],
                    limit=config["resolution_limit"], timeout=config["query_timeout"])
                if transport == "best_effort" and targets_complete and not missing:
                    tolerated = best_effort(probe, delegation)
                probe["restricted"] = bool(excluded or tolerated or missing or not targets_complete)
                if missing or not targets_complete:
                    probe["complete"] = False
                direct = apply_probes(state, probe, config, now, approved)
                replication = probe_replication(state, probe, config, now)
            else:
                probe = empty_probe
                direct = status(3, "No approved baseline" if not approved else "No authoritative query endpoints", checked=0)
                replication = status(3, "No baseline query evidence for replication")
            # This operation is deliberately after probing and has its own budget.
            census, failures, requested, unavailable = collect_census(root, config, servers)
            census_changes(state, census, approved, config, now)
            discovery_error = stage_discovery(root, state, config, servers, census, now)
            current = next(iter(census.values()), None)
            if transfer == "required" and not config["sources"] and (missing or not targets_complete):
                failures.append("Not all authoritative nameservers have eligible transfer destinations")
            all_census = bool(requested) and not failures and len(census) == len(requested)
            consistent = bool(census) and len({item["hash"] for item in census.values()}) == 1
            if current is not None:
                # current is a complete snapshot of one source; never query fragments.
                core.observe(state, current, config, now, consistent and all_census)
                state["current_source"] = next(iter(census))
            state["last_attempt_ok"] = all_census and consistent
            state["last_attempt_at"] = now
            state["consistent"] = all_census and consistent
            collection = collection_status(transfer, census, failures, requested, unavailable, consistent)
            public_transfers = {source[5:] for source in census if source.startswith("axfr:")}
            selected_complete = (bool(servers) and targets_complete and not missing
                                 and set(servers).issubset(public_transfers))
            full_zone = selected_complete and not excluded
            if config["discover_authorities"]:
                selected_complete = selected_complete and bool(delegation.get("complete"))
                full_zone = full_zone and bool(delegation.get("complete"))
            baseline_result = baseline_status(state, approval_error or discovery_error, int(time.time()))
            expected, checked = probe["expected"], probe["checked"]
            excluded_count = probe.get("excluded_count", len(probe["excluded"]))
            coverage_complete = bool(approved and servers and targets_complete and probe["complete"] and
                                     checked == expected and expected > 0)
            coverage_details = list(probe.get("excluded", []))[:core.MAX_DETAIL]
            if not targets_complete:
                coverage_details.append("Target limit exceeded; some discovered endpoints were not queried")
            if excluded or tolerated or missing:
                coverage_details.append(f"Transport {transport}: {len(excluded)} excluded, "
                                        f"{len(tolerated)} redundant endpoints unavailable, {len(missing)} unreachable NS")
            if not full_zone:
                coverage_details.append("Unknown owner names and unqueried RR types cannot be excluded without complete live transfers")
            if not coverage_complete:
                coverage_level = 3
            else:
                coverage_level = 0 if full_zone and approved.get("completeness", "complete") == "complete" else 1
            if approved and approved.get("completeness") == "partial":
                coverage_details.append("Approved reference is PARTIAL; review a complete transfer or import before claiming complete baseline coverage")
            coverage = status(
                coverage_level, f"{checked}/{expected} known RRset answers verified; "
                f"{excluded_count} records/sets excluded from direct queries; "
                + ("complete live census available" if full_zone else "no complete live zone census"),
                coverage_details, checked=checked, expected=expected, full_zone=full_zone)
            server_results = probe["server_results"]
            failures_count = sum(int(value.get("failed", 0)) for ip, value in server_results.items()
                                 if ip not in tolerated)
            covered_servers = sum(int(value.get("checked", 0)) > 0 for value in server_results.values())
            available = servers and covered_servers + len(tolerated) == len(servers) and targets_complete
            availability = status(
                2 if failures_count else (0 if available and not missing else 3),
                f"{covered_servers}/{len(servers)} authoritative endpoints supplied usable answers; "
                f"{failures_count} failed queries; {transport}: {len(excluded)} excluded, "
                f"{len(tolerated)} redundant outages, {len(missing)} NS without eligible transport",
                [f"No eligible address: {name}" for name in missing] +
                [f"Redundant endpoint unavailable: {ip}" for ip in tolerated] +
                [f"Excluded by policy: {ip}" for ip in excluded] +
                [f"{server}: {value.get('checked', 0)} answers, {value.get('failed', 0)} failures"
                 for server, value in server_results.items()])
            changes = aggregate_changes(state, config, direct, approved)
            integrity = status(changes["state"], changes["summary"], changes["details"])
            if not coverage_complete and integrity["state"] != 2:
                integrity = status(3, "Baseline integrity only partially checked", integrity["details"])
            can_recheck = full_zone or (selected_complete and "census_mismatch_endpoints" in state)
            census_replica = census_replication(state, census, can_recheck, config, now)
            if census_replica is not None:
                replication = status(combine([replication["state"], census_replica["state"]]),
                                     census_replica["summary"],
                                     [replication["summary"]] + census_replica["details"] + replication["details"])
            core.trim_history(state)
            try:
                core.write_state(path, state)
            except (OSError, ValueError):
                # Reporting already observed critical answers takes precedence over
                # history availability; never turn a proven compromise into UNKNOWN.
                collection = status(2, "Private evidence could not be persisted; current DNS results remain valid",
                                    ["Check site disk space, ownership and state-size bounds"])
            inventory = approved or current
            return {
                "zone": zone, "mode": "external", "ok": True, "observed_at": int(time.time()),
                "policy": {"transport": transport, "transfer": transfer, "selected": len(servers),
                           "excluded": len(excluded), "redundant_outages": len(tolerated), "missing_ns": len(missing)},
                "records": inventory["records"] if inventory else [],
                "hash": inventory["hash"] if inventory else None,
                "inventory_source": ("approved_partial_baseline" if approved.get("completeness") == "partial" else "approved_baseline") if approved else ("live_snapshot" if current else "none"),
                "inventory_observed_at": (approved.get("approved_at", 0) if approved else
                                          (now if current else None)),
                "collection": collection, "integrity": integrity, "changes": changes,
                "replication": replication, "resolution": direct, "availability": availability,
                "delegation": delegation_result, "coverage": coverage, "baseline": baseline_result,
                "candidate": candidate_payload(state),
                "delegation_candidate": state.get("delegation_candidate") if state.get("delegation_last_complete") and
                    state.get("approved_delegation", {}).get("hash") != (state.get("delegation_candidate") or {}).get("hash") else None,
            }
    except (dns.exception.DNSException, OSError, EOFError, ValueError, KeyError, TypeError):
        return {"zone": zone, "mode": "external", "ok": False,
                "error": "Independent DNS monitoring failed; inspect private state, rule settings and site permissions"}
