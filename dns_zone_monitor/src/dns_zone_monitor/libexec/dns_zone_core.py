"""Read authoritative DNS snapshots and compare them against explicit approvals.

Runs as the Checkmk site user. All configuration is operator-controlled; DNS
records and transfer responses are untrusted. Persistent state is private,
locked and atomically replaced. No DNS records are modified.
"""
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import fnmatch
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.tsigkeyring
import dns.zone

MAX_RECORDS = 20000
MAX_INPUT = 16 * 1024 * 1024
MAX_STATE = 96 * 1024 * 1024
MAX_HISTORY = 30
MAX_DETAIL = 25
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
SCHEMA = 1


def encoded(value):
    """Stable UTF-8 JSON, also safe for one Checkmk agent section line."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    """Versioned content identity, independent of record and message order."""
    return hashlib.sha256(encoded([SCHEMA, value])).hexdigest()


def zone_name(value):
    """Validate an absolute DNS zone name and normalize case."""
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValueError("Invalid zone name")
    name = dns.name.from_text(value, origin=dns.name.root).canonicalize()
    if name == dns.name.root:
        raise ValueError("Root zone is not supported")
    return name.to_text()


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid file or host identifier")
    return value


def private_dir(path):
    """Require a private, site-owned directory; never follow a state symlink."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise ValueError("State directory must be site-owned and mode 0700")
    return path


def private_read(path, limit, max_age=None):
    """Read bounded, regular, site-owned files without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise ValueError("Input file must be site-owned and private")
        if max_age is not None and not 0 <= time.time() - metadata.st_mtime <= max_age:
            raise ValueError("Zone export is stale or future-dated")
        if metadata.st_size > limit:
            raise ValueError("Input exceeds size limit")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Input exceeds size limit")
        return data


def write_state(path, value):
    """Atomic replacement and durable commit of the entire state transaction."""
    data = encoded(value)
    if len(data) > MAX_STATE:
        raise ValueError("State exceeds size limit")
    fd, name = tempfile.mkstemp(prefix=".snapshot-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextlib.contextmanager
def locked_state(root, host, zone):
    """Serialize polling and explicit approval per site host and zone."""
    key = digest([host, zone])
    path = root / (key + ".json")
    fd = os.open(root / (key + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise ValueError("Unsafe state lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            state = json.loads(private_read(path, MAX_STATE))
        except FileNotFoundError:
            state = {"schema": SCHEMA, "host": host, "zone": zone, "approved": None,
                     "current": None, "history": [], "mismatch_since": None}
        if (state["schema"], state["host"], state["zone"]) != (SCHEMA, host, zone):
            raise ValueError("Unexpected state identity or schema")
        for name in ("approved", "current", "approval_candidate"):
            snap = state.get(name)
            if snap is not None and (len(snap["records"]) > MAX_RECORDS or
                                     digest(snap["records"]) != snap["hash"]):
                raise ValueError("Invalid persisted snapshot identity")
        for name in ("approved_delegation", "delegation_candidate"):
            saved = state.get(name)
            if saved is not None and digest(saved["data"]) != saved["hash"]:
                raise ValueError("Invalid persisted delegation identity")
        yield path, state
    finally:
        os.close(fd)


def record(owner, ttl, rdata, origin):
    """Canonical wire RDATA retains unknown types and case-insensitive DNS names."""
    wire = rdata.to_digestable(origin=origin)
    canonical = dns.rdata.from_wire(rdata.rdclass, rdata.rdtype, wire, 0, len(wire))
    return [owner.derelativize(origin).canonicalize().to_text(),
            dns.rdatatype.to_text(rdata.rdtype), int(ttl), wire.hex(),
            canonical.to_text(origin=origin, relativize=False)]


def snapshot(zone, zone_data):
    """Require a complete apex SOA/NS, then normalize all IN resource records."""
    origin = dns.name.from_text(zone)
    if zone_data.origin != origin or zone_data.rdclass != dns.rdataclass.IN:
        raise ValueError("Unexpected zone origin")
    zone_data.check_origin()
    records = []
    for owner, node in zone_data.nodes.items():
        if not owner.derelativize(origin).is_subdomain(origin):
            raise ValueError("Out-of-zone record")
        for rdataset in node.rdatasets:
            for rdata in rdataset:
                records.append(record(owner, rdataset.ttl, rdata, origin))
                if len(records) > MAX_RECORDS:
                    raise ValueError("Record limit exceeded")
    records.sort()
    if len(encoded(records)) > MAX_INPUT:
        raise ValueError("Snapshot exceeds size limit")
    return {"hash": digest(records), "records": records}


def collect_axfr(zone, address, root, key_id, deadline):
    """Bound TCP AXFR by time, record count and wire size; dnspython validates closure."""
    ipaddress.ip_address(address)
    kwargs = {}
    if key_id:
        key = json.loads(private_read(private_dir(root / "keys") / (identifier(key_id) + ".json"), 8192))
        kwargs = {"keyring": dns.tsigkeyring.from_text({key["name"]: key["secret"]}),
                  "keyname": key["name"], "keyalgorithm": key.get("algorithm", "hmac-sha256")}
    remaining = min(8.0, deadline - time.monotonic())
    if remaining <= 0:
        raise ValueError("Collection time budget exhausted")
    transfer = dns.query.xfr(address, zone, timeout=min(3.0, remaining), lifetime=remaining,
                             relativize=False, **kwargs)

    def bounded():
        count = size = 0
        for message in transfer:
            count += sum(len(rrset) for rrset in message.answer)
            size += len(message.wire) if message.wire is not None else len(message.to_wire())
            if count > MAX_RECORDS + 1 or size > MAX_INPUT or time.monotonic() > deadline:
                raise ValueError("Transfer limit exceeded")
            yield message

    try:
        return snapshot(zone, dns.zone.from_xfr(bounded(), relativize=False))
    finally:
        transfer.close()


def collect(source, zone, root, key_id, age, deadline):
    """Collect a whole zone by AXFR or an explicitly staged standard zone export."""
    kind, value = source.split(":", 1)
    if kind == "axfr":
        return collect_axfr(zone, value, root, key_id, deadline)
    if kind == "file":
        data = private_read(private_dir(root / "imports") / (identifier(value) + ".zone"),
                            MAX_INPUT, age)
        parsed = dns.zone.from_text(data.decode("utf-8-sig"), origin=zone, relativize=False,
                                    allow_include=False, allow_directives={"$ORIGIN", "$TTL"})
        return snapshot(zone, parsed)
    raise ValueError("Unsupported source type")


def diff(old, new):
    """Classify RRset changes without falsely pairing multiple A/AAAA values."""
    def grouped(records):
        result = {}
        for owner, kind, ttl, wire, display in records:
            result.setdefault((owner, kind), []).append([ttl, wire, display])
        return result

    a, b = grouped(old), grouped(new)
    return [{"owner": owner, "type": kind, "before": a.get((owner, kind), []),
             "after": b.get((owner, kind), [])}
            for owner, kind in sorted(a.keys() | b.keys()) if a.get((owner, kind)) != b.get((owner, kind))]


def serial_only(change):
    """Ignore normal SOA serial progression for alarms, but never for history."""
    a, b = change["before"], change["after"]
    if change["type"] != "SOA" or len(a) != 1 or len(b) != 1 or a[0][0] != b[0][0]:
        return False
    left, right = a[0][2].split(), b[0][2].split()
    return len(left) == len(right) == 7 and left[:2] + left[3:] == right[:2] + right[3:]


def severity(change, config):
    """Protection takes precedence over explicitly muted names and RR types."""
    owner = change["owner"]
    if any(fnmatch.fnmatchcase(owner, pattern.lower()) for pattern in config.get("protected", [])):
        return 2
    substituted = bool(change.get("after_types") and set(change["after_types"]) != {change["type"]})
    if serial_only(change) or (not substituted and change["type"] in config.get("muted_types", [])):
        return 0
    if any(fnmatch.fnmatchcase(owner, pattern.lower()) for pattern in config.get("muted", [])):
        return 0
    return config.get("change_state", 1)


def validate_config(raw):
    """Validate all operator inputs before issuing any network request.

    External mode is the default. Explicit zone mode retains the original
    transfer-only semantics for private DNS integrations.
    """
    if not isinstance(raw, dict):
        raise ValueError("Invalid rule")
    zones = raw.get("zones")
    if not isinstance(zones, list) or not 1 <= len(zones) <= 16:
        raise ValueError("Configure 1 to 16 zones per host")
    seen = set()
    for entry in zones:
        if not isinstance(entry, dict):
            raise ValueError("Invalid zone configuration")
        entry["zone"] = zone_name(entry.get("zone"))
        if entry["zone"] in seen:
            raise ValueError("Duplicate zone")
        seen.add(entry["zone"])
        mode = entry.setdefault("mode", "external")
        if mode not in ("external", "zone"):
            raise ValueError("Unknown monitoring mode")
        sources = entry.setdefault("sources", [])
        if (not isinstance(sources, list) or len(sources) > 8 or
                any(not isinstance(s, str) for s in sources) or len(set(sources)) != len(sources)):
            raise ValueError("Configure up to 8 distinct sources")
        if mode == "zone" and not sources:
            raise ValueError("Zone mode requires a complete source")
        for source in sources:
            kind, value = source.split(":", 1)
            if kind == "axfr":
                ipaddress.ip_address(value)
            elif kind == "file":
                identifier(value)
            else:
                raise ValueError("Unknown source type")
        servers = entry.setdefault("query_servers", [])
        if not isinstance(servers, list) or len(servers) > 16:
            raise ValueError("Configure up to 16 query endpoints")
        entry["query_servers"] = sorted({str(ipaddress.ip_address(ip)) for ip in servers})
        discovery = entry.setdefault("discover_authorities", True)
        if type(discovery) is not bool:
            raise ValueError("Invalid authority-discovery setting")
        if entry.get("key"):
            identifier(entry["key"])
        if isinstance(entry.get("change_state"), str):
            entry["change_state"] = {"warning": 1, "critical": 2}.get(entry["change_state"], -1)
        bounds = (
            ("replication_grace", 300, 0, 86400),
            ("export_max_age", 900, 1, 86400),
            ("resolution_limit", 20000 if mode == "external" else 0,
             1 if mode == "external" else 0, 200000),
            ("query_budget", 45, 5, 300),
            ("collect_budget", 8, 1, 60),
            ("change_state", 2 if mode == "external" else 1, 1, 2),
        )
        for field, default, minimum, maximum in bounds:
            value = entry.setdefault(field, default)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError("Invalid numeric rule parameter: " + field)
        timeout = entry.setdefault("query_timeout", 2.0)
        if type(timeout) not in (int, float) or not 0.2 <= timeout <= 10:
            raise ValueError("Invalid DNS query timeout")
        for field in ("protected", "muted", "muted_types"):
            values = entry.get(field, [])
            if not isinstance(values, list) or len(values) > 100 or any(
                not isinstance(v, str) or not v or len(v) > 255 or
                any(ord(c) < 32 for c in v) for v in values
            ):
                raise ValueError("Invalid policy list")
        for kind in entry.get("muted_types", []):
            dns.rdatatype.from_text(kind)
    return zones


def resolution(zone, records, sources, limit, deadline):
    """Check authoritative answers for non-delegated RRsets, not glue or DNSSEC proof records.

    A bounded, incomplete run is UNKNOWN, never silently reported as full coverage.
    """
    if not limit:
        return {"state": 0, "summary": "Active resolution disabled", "checked": 0}
    addresses = [s.split(":", 1)[1] for s in sources if s.startswith("axfr:")]
    if not addresses:
        return {"state": 3, "summary": "Active resolution needs an AXFR source", "checked": 0}
    origin = dns.name.from_text(zone)
    delegated = {dns.name.from_text(r[0]) for r in records if r[1] == "NS" and r[0] != zone}
    groups = {}
    skipped = 0
    for owner, kind, ttl, wire, _ in records:
        name = dns.name.from_text(owner)
        if kind in {"RRSIG", "NSEC", "NSEC3"} or any(name.is_subdomain(cut) for cut in delegated):
            skipped += 1
            continue
        groups.setdefault((owner, kind), set()).add((ttl, wire))
    checked = 0
    errors = []
    for address in addresses:
        for (owner, kind), expected in groups.items():
            if checked >= limit or deadline - time.monotonic() < 0.1:
                return {"state": 2 if errors else 3, "summary": f"Incomplete resolution: {checked}/{len(groups)*len(addresses)} RRsets, {len(errors)} failures; {skipped} excluded records",
                        "checked": checked, "details": errors[:MAX_DETAIL]}
            checked += 1
            try:
                query = dns.message.make_query(owner, kind, want_dnssec=True)
                query.flags &= ~dns.flags.RD
                reply = dns.query.tcp(query, address, timeout=min(2.0, deadline - time.monotonic()))
                actual = {(rr.ttl, r.to_digestable(origin=origin).hex()) for rr in reply.answer
                          if rr.name.canonicalize().to_text() == owner and dns.rdatatype.to_text(rr.rdtype) == kind
                          for r in rr}
                if reply.rcode() != dns.rcode.NOERROR or not reply.flags & dns.flags.AA or actual != expected:
                    errors.append(f"{address}: {owner} {kind}: authoritative RRset differs")
            except (dns.exception.DNSException, OSError, ValueError):
                errors.append(f"{address}: {owner} {kind}: query failed")
    return {"state": 2 if errors else 0, "summary": f"{checked} RRsets checked; {len(errors)} failures; {skipped} excluded records",
            "checked": checked, "details": errors[:MAX_DETAIL]}


def observe(state, current, config, now, consistent):
    """Record every observed transition and preserve approved baseline across polls."""
    previous = state["current"]
    if previous is None or previous["hash"] != current["hash"]:
        state["history"].append({"at": now, "event": "observation",
                                 "from": previous["hash"] if previous else None, "to": current["hash"],
                                 "changes": diff(previous["records"], current["records"]) if previous else []})
    state["current"] = current
    state["observed_at"] = now
    state["last_attempt_ok"] = True
    state["last_attempt_at"] = now
    state["consistent"] = consistent
    if consistent:
        state["mismatch_since"] = None
    elif state["mismatch_since"] is None:
        state["mismatch_since"] = now
    state["history"] = state["history"][-MAX_HISTORY:]
    while len(state["history"]) > 1 and len(encoded(state)) > MAX_STATE:
        state["history"].pop(0)
    approved = state["approved"]
    if approved is None:
        return {"state": 1, "summary": "Initial baseline requires explicit approval",
                "count": 0, "details": []}
    changes = diff(approved["records"], current["records"])
    levels = [severity(change, config) for change in changes]
    details = []
    for level, change in sorted(zip(levels, changes), key=lambda x: -x[0])[:MAX_DETAIL]:
        details.append(f"{change['owner']} {change['type']}: {json.dumps(change['before'], ensure_ascii=True)} -> {json.dumps(change['after'], ensure_ascii=True)} (severity {level})"[:2000])
    return {"state": max(levels, default=0), "summary": f"{len(changes)} changed RRsets; {sum(x == 2 for x in levels)} protected; {sum(x == 0 for x in levels)} muted",
            "count": len(changes), "details": details}


def poll_zone(root, host, config, deadline):
    """Do not treat incomplete collection, corruption or lock contention as deletion."""
    zone = config["zone"]
    result = {"zone": zone, "ok": False}
    try:
        sources = config["sources"]
        with locked_state(root, host, zone) as (path, state):
            snapshots = []
            failures = []
            for source in sources:
                try:
                    if time.monotonic() >= deadline:
                        raise ValueError("Collection time budget exhausted")
                    snapshots.append(collect(source, zone, root, config.get("key"), config["export_max_age"], deadline))
                except (dns.exception.DNSException, OSError, EOFError, ValueError, KeyError, TypeError):
                    snapshots.append(None)
                    failures.append(source)
            if failures:
                state["last_attempt_ok"] = False
                state["last_attempt_at"] = int(time.time())
                write_state(path, state)
                result["error"] = "Incomplete collection; failed sources: " + ", ".join(failures)
                return result
            primary = snapshots[0]
            consistent = all(s["hash"] == primary["hash"] for s in snapshots)
            now = int(time.time())
            changes = observe(state, primary, config, now, consistent)
            replica_details = []
            for source, replica in zip(sources, snapshots):
                if replica["hash"] != primary["hash"]:
                    changed = diff(primary["records"], replica["records"])
                    replica_details.append(f"{source}: {len(changed)} RRsets differ; SHA-256 {replica['hash']}")
                    for change in changed[:3]:
                        replica_details.append(f"{source}: {change['owner']} {change['type']}"[:2000])
            replication = {"state": 0 if consistent else (1 if now - state["mismatch_since"] < config["replication_grace"] else 2),
                           "summary": f"{sum(s['hash'] == primary['hash'] for s in snapshots)}/{len(snapshots)} sources match primary",
                           "details": replica_details[:MAX_DETAIL]}
            state["sources"] = {source: replica["hash"] for source, replica in zip(sources, snapshots)}
            write_state(path, state)
        result.update(ok=True, records=primary["records"], hash=primary["hash"], observed_at=now,
                      changes=changes, replication=replication,
                      resolution=resolution(zone, primary["records"], sources, config["resolution_limit"], deadline))
    except (dns.exception.DNSException, OSError, EOFError, ValueError, KeyError, TypeError):
        result = {"zone": zone, "ok": False, "error": "Collection or private state transaction failed; investigate site permissions and configuration"}
    return result


def poll(root, host, config, deadline=None):
    """Select independent external probing or explicit transfer-only monitoring."""
    if config.get("mode", "external") == "external":
        from dns_zone_external import poll_external
        return poll_external(root, host, config)
    return poll_zone(root, host, config, deadline or time.monotonic() + 45)


def stage_baseline(root, host, zone, file_id):
    """Stage a trusted historical export for explicit exact-hash approval.

    The file's age is deliberately irrelevant: it is a desired reference, not
    evidence about current DNS. Staging never changes the approved baseline.
    """
    data = private_read(private_dir(root / "imports") / (identifier(file_id) + ".zone"),
                        MAX_INPUT)
    current = snapshot(zone, dns.zone.from_text(
        data.decode("utf-8-sig"), origin=zone, relativize=False,
        allow_include=False, allow_directives={"$ORIGIN", "$TTL"}))
    now = int(time.time())
    with locked_state(root, host, zone) as (path, state):
        state["approval_candidate"] = dict(current, staged_at=now,
                                            provenance="trusted-import:" + file_id)
        write_state(path, state)
    return {"hash": current["hash"], "records": len(current["records"]),
            "provenance": "trusted-import:" + file_id}


def approve(root, host, zone, expected, max_age):
    """Approve an exact reviewed reference; never approve query-derived fragments."""
    with locked_state(root, host, zone) as (path, state):
        now = int(time.time())
        candidate = state.get("approval_candidate")
        if candidate is not None:
            current = candidate
            observed_at = candidate["staged_at"]
        else:
            current = state["current"]
            observed_at = state.get("observed_at", 0)
            if not state.get("consistent") or not state.get("last_attempt_ok"):
                raise ValueError("Approval requires a complete consistent observation")
        if (current is None or current["hash"] != expected or
                digest(current["records"]) != expected or
                not 0 <= now - observed_at <= max_age):
            raise ValueError("Approval requires the exact recent reviewed candidate")
        previous = state["approved"]["hash"] if state["approved"] else None
        state["approved"] = {"hash": expected, "records": current["records"],
                             "approved_at": now,
                             "provenance": current.get("provenance", "complete-zone-observation")}
        state.pop("approval_candidate", None)
        state["probe_findings"] = {}
        state.pop("probe_overflow", None)
        state.pop("census_overflow", None)
        state["snapshot_findings"] = {}
        state.pop("probe_signature", None)
        state["history"].append({"at": now, "event": "approval", "from": previous,
                                 "to": expected, "provenance": state["approved"]["provenance"]})
        trim_history(state)
        write_state(path, state)


def history_event(state, event):
    """Retain bounded recent events immediately, including large query batches."""
    state["history"].append(event)
    state["history"] = state["history"][-MAX_HISTORY:]


def trim_history(state):
    """Bound retained observed transitions without dropping pending findings."""
    state["history"] = state["history"][-MAX_HISTORY:]
    while len(state["history"]) > 1 and len(encoded(state)) > MAX_STATE:
        state["history"].pop(0)


def approve_delegation(root, host, zone, expected, max_age):
    """Separately approve exact complete parent NS/DS/glue and address evidence."""
    with locked_state(root, host, zone) as (path, state):
        now = int(time.time())
        candidate = state.get("delegation_candidate")
        if (not candidate or candidate["hash"] != expected or
                digest(candidate["data"]) != expected or
                not 0 <= now - candidate["observed_at"] <= max_age or
                not state.get("delegation_last_complete")):
            raise ValueError("Delegation approval requires exact recent complete evidence")
        previous = state.get("approved_delegation", {}).get("hash")
        state["approved_delegation"] = dict(candidate, approved_at=now)
        # Approval resolves this evidence even if the next discovery is incomplete.
        state.pop("delegation_pending", None)
        state["history"].append({"at": now, "event": "delegation-approval",
                                 "from": previous, "to": expected})
        trim_history(state)
        write_state(path, state)


def emission(result, limit):
    """Bound inventory output without concealing independently proven alarms."""
    data = encoded(result)
    if len(data) <= limit:
        return data
    if result.get("mode") == "external" and result.get("ok"):
        compact = dict(result, records=[], hash=None,
                       inventory_source="none", inventory_observed_at=None)
        compact["collection"] = {
            "state": 2, "summary": "Inventory output exceeds per-zone budget; DNS checks remain active",
            "details": ["Distribute large inventories over multiple Checkmk hosts"],
        }
        data = encoded(compact)
        if len(data) <= limit:
            return data
        for key in ("integrity", "changes", "replication", "resolution", "availability",
                    "delegation", "coverage", "baseline"):
            compact[key] = dict(compact[key], details=[])
        return encoded(compact)
    return encoded({"zone": result["zone"], "mode": result.get("mode", "zone"),
                    "ok": False, "error": "Rule output exceeds zone budget; distribute zones across hosts"})


def main():
    """Poll via Checkmk or run the explicit site-user inspect/approve interface."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--config")
    modes.add_argument("--inspect")
    modes.add_argument("--approve")
    modes.add_argument("--stage-baseline")
    modes.add_argument("--approve-delegation")
    parser.add_argument("--file")
    parser.add_argument("--hash")
    parser.add_argument("--max-age", type=int, default=300)
    args = parser.parse_args()
    host = identifier(args.host)
    root = private_dir(Path(os.environ["OMD_ROOT"]) / "var/check_mk/dns_zone_monitor")
    if args.inspect:
        with locked_state(root, host, zone_name(args.inspect)) as (_, state):
            print(encoded(state).decode())
        return
    if args.stage_baseline:
        if not args.file:
            parser.error("--stage-baseline requires --file with a private import ID")
        print(encoded(stage_baseline(root, host, zone_name(args.stage_baseline), args.file)).decode())
        return
    if args.approve or args.approve_delegation:
        if not args.hash or not re.fullmatch(r"[a-f0-9]{64}", args.hash) or not 1 <= args.max_age <= 3600:
            parser.error("Provide an exact SHA-256 hash and age between 1 and 3600 seconds")
        if args.approve:
            approve(root, host, zone_name(args.approve), args.hash, args.max_age)
            print("Baseline approved")
        else:
            approve_delegation(root, host, zone_name(args.approve_delegation), args.hash, args.max_age)
            print("Delegation approved")
        return
    if len(args.config) > 65536:
        parser.error("Configuration too large")
    configs = validate_config(json.loads(args.config))
    print("<<<dns_zone_monitor:sep(0)>>>", flush=True)
    # Independent zones share a bounded worker pool, not one starvation-prone
    # time budget. A finished zone keeps its actual observation timestamp.
    with ThreadPoolExecutor(max_workers=min(4, len(configs))) as pool:
        futures = {pool.submit(poll, root, host, config): config for config in configs}
        for future in as_completed(futures):
            result = future.result()
            data = emission(result, 32 * 1024 * 1024 // len(configs))
            print(data.decode(), flush=True)
