"""Probe approved DNS RRsets directly against authoritative servers.

This Checkmk-site helper never uses a recursive resolver, provider API, or a
fresh transfer as the expected state. It accepts a trusted canonical baseline,
but validates its shape and all untrusted DNS responses. Plain DNS authority is
not cryptographic authenticity: this module does not claim DNSSEC validation.

Each TCP response is bounded by the DNS wire limit. A small worker pool, a
shared monotonic deadline, a query cap, and an aggregate result cap prevent a
large or unavailable zone from exhausting the collector. Incomplete evidence
is returned explicitly and can never be interpreted as a complete zone export.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import hashlib
import ipaddress
import json
import math
import time
from typing import Any

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.opcode
import dns.query
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype

MAX_RECORDS = 20000
MAX_SERVERS = 128
MAX_QUERIES = 200000
MAX_RESPONSE_RECORDS = 4096
MAX_RESULT_BYTES = 32 * 1024 * 1024
MAX_BASELINE_BYTES = 16 * 1024 * 1024
MAX_EXCLUSION_DETAILS = 100
MAX_OVERFLOW_DETAILS = 25
VOLATILE_TYPES = frozenset(("RRSIG", "NSEC", "NSEC3"))
NON_ZONE_TYPES = frozenset(("OPT", "TSIG", "TKEY", "ANY", "AXFR", "IXFR"))
Record = list[Any]


def _canonical_record(owner: dns.name.Name, ttl: int, data: dns.rdata.Rdata) -> Record:
    """Return canonical RDATA with DNS-name case folded and opaque data retained."""
    wire = data.to_digestable(origin=dns.name.root)
    parsed = dns.rdata.from_wire(data.rdclass, data.rdtype, wire, 0, len(wire))
    return [
        owner.canonicalize().to_text(),
        dns.rdatatype.to_text(data.rdtype),
        ttl,
        wire.hex(),
        parsed.to_text(origin=dns.name.root, relativize=False),
    ]


def _groups(zone: str, records: list[Record]) -> tuple[dict[tuple[str, str], list[Record]], list[str]]:
    """Validate the baseline and identify data not directly served by this zone.

    Parent-side NS and DS at a child delegation remain queryable. Glue and
    records below a delegation/DNAME are not incorrectly compared to child-zone
    answers. Volatile DNSSEC proof/signature records remain an explicit gap.
    """
    if not isinstance(zone, str) or not zone or len(zone) > 253:
        raise ValueError("Invalid zone")
    origin = dns.name.from_text(zone).canonicalize()
    if origin == dns.name.root:
        raise ValueError("Root zone is not supported")
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError("Baseline must contain 1 to 20000 records")
    if len(json.dumps(records, ensure_ascii=True, separators=(",", ":")).encode()) > MAX_BASELINE_BYTES:
        raise ValueError("Baseline exceeds size limit")
    groups: dict[tuple[str, str], list[Record]] = {}
    seen = set()
    for entry in records:
        if not isinstance(entry, list) or len(entry) != 5:
            raise ValueError("Invalid baseline record")
        owner, kind, ttl, wire, display = entry
        if not isinstance(owner, str) or len(owner) > 1024 or not isinstance(kind, str):
            raise ValueError("Invalid baseline owner or type")
        if type(ttl) is not int or not 0 <= ttl <= 2147483647:
            raise ValueError("Invalid baseline TTL")
        if not isinstance(wire, str) or len(wire) > 131070 or not isinstance(display, str):
            raise ValueError("Invalid baseline RDATA")
        name = dns.name.from_text(owner).canonicalize()
        if not name.is_subdomain(origin):
            raise ValueError("Baseline contains out-of-zone record")
        rtype = dns.rdatatype.from_text(kind)
        canonical_type = dns.rdatatype.to_text(rtype)
        if canonical_type in NON_ZONE_TYPES:
            raise ValueError("Meta-query type cannot be monitored as a zone record")
        blob = bytes.fromhex(wire)
        data = dns.rdata.from_wire(dns.rdataclass.IN, rtype, blob, 0, len(blob))
        item = _canonical_record(name, ttl, data)
        identity = tuple(item)
        if identity in seen:
            continue
        seen.add(identity)
        groups.setdefault((item[0], item[1]), []).append(item)
    for (_, kind), expected in groups.items():
        expected.sort()
        # RRSIG at one owner covers multiple RRsets, each with its own TTL.
        # These volatile records are excluded below, not malformed baseline data.
        if kind not in VOLATILE_TYPES and len({item[2] for item in expected}) != 1:
            raise ValueError("Baseline RRset contains inconsistent TTLs")
    cuts = [
        dns.name.from_text(owner) for owner, kind in groups
        if kind == "NS" and dns.name.from_text(owner) != origin
    ]
    dnames = [dns.name.from_text(owner) for owner, kind in groups if kind == "DNAME"]
    eligible = {}
    excluded = []
    for key, expected in groups.items():
        owner, kind = key
        name = dns.name.from_text(owner)
        reason = None
        if kind in VOLATILE_TYPES:
            reason = "volatile DNSSEC proof or signature"
        elif any(name != ancestor and name.is_subdomain(ancestor) for ancestor in dnames):
            reason = "below DNAME"
        elif any(
            name.is_subdomain(cut) and not (name == cut and kind in ("NS", "DS"))
            for cut in cuts
        ):
            reason = "delegation glue or below a child zone"
        if reason:
            excluded.append(f"{owner} {kind}: {reason}")
        else:
            eligible[key] = expected
    return eligible, excluded


def _rrsets(section: list, owner: dns.name.Name, kind: int) -> list:
    """Select only exact owner/type/class RRsets, without following aliases."""
    return [
        rr for rr in section
        if rr.name.canonicalize() == owner
        and rr.rdtype == kind and rr.rdclass == dns.rdataclass.IN
    ]


def _as_records(rrsets: list) -> list[Record]:
    """Normalize all RRset members; reject inconsistent TTLs and duplicate wire data."""
    records = [_canonical_record(rr.name, rr.ttl, item) for rr in rrsets for item in rr]
    if len({item[2] for item in records}) > 1:
        raise ValueError("Inconsistent response RRset TTLs")
    return [list(item) for item in sorted({tuple(record) for record in records})]


def _authoritative_negative(reply: dns.message.Message, zone: dns.name.Name) -> bool:
    """Require the exact monitored zone's SOA for negative baseline evidence."""
    soas = _rrsets(reply.authority, zone, dns.rdatatype.SOA)
    return bool(reply.flags & dns.flags.AA) and sum(len(rr) for rr in soas) == 1


def _interpret(
    query: dns.message.Message,
    reply: dns.message.Message,
    zone: dns.name.Name,
    owner: dns.name.Name,
    kind: int,
    parent_ns: bool,
) -> tuple[list[Record], str]:
    """Return a proven authoritative answer or fail without inventing a deletion."""
    if not query.is_response(reply) or reply.opcode() != dns.opcode.QUERY or reply.flags & dns.flags.TC:
        raise ValueError("Mismatched or truncated DNS response")
    if sum(len(rr) for section in (reply.answer, reply.authority, reply.additional) for rr in section) > MAX_RESPONSE_RECORDS:
        raise ValueError("DNS response record limit exceeded")
    wire = reply.wire if reply.wire is not None else reply.to_wire(max_size=65535)
    if len(wire) > 65535:
        raise ValueError("DNS response size limit exceeded")
    rcode = reply.rcode()
    if rcode not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
        raise ValueError("DNS server returned " + dns.rcode.to_text(rcode))

    exact = _rrsets(reply.answer, owner, kind)
    aliases = _rrsets(reply.answer, owner, dns.rdatatype.CNAME) if kind != dns.rdatatype.CNAME else []
    if exact and aliases:
        raise ValueError("Response contains both CNAME and requested RRset")

    if parent_ns:
        referrals = _rrsets(reply.authority, owner, dns.rdatatype.NS)
        if referrals and not reply.flags & dns.flags.AA and not reply.answer and rcode == dns.rcode.NOERROR:
            return _as_records(referrals), "parent referral"
        # A server hosting both parent and child can answer from the child. Such
        # an answer does not prove what the parent delegation contains.
        if exact:
            raise ValueError("Child-side NS answer cannot prove parent delegation")

    if not reply.flags & dns.flags.AA:
        raise ValueError("Response is not authoritative")
    if aliases:
        # Even if the alias target is NXDOMAIN, the alias at the queried owner
        # is positively observed. Do not follow it or call it a deletion.
        return _as_records(aliases), "CNAME replacement"
    if exact:
        if rcode != dns.rcode.NOERROR:
            raise ValueError("Conflicting positive and negative DNS response")
        return _as_records(exact), "authoritative answer"
    if reply.answer:
        raise ValueError("Unexpected answer data cannot prove a negative RRset")
    if _authoritative_negative(reply, zone):
        return [], "NXDOMAIN" if rcode == dns.rcode.NXDOMAIN else "NODATA"
    raise ValueError("Missing monitored-zone SOA for negative DNS response")


def _probe_one(
    zone: dns.name.Name,
    key: tuple[str, str],
    expected: list[Record],
    server: str,
    deadline: float,
    timeout: float,
) -> dict[str, Any]:
    """Run one bounded TCP query; turn transport/authority failures into missing evidence."""
    owner, kind = key
    observation = {
        "server": server, "owner": owner, "type": kind, "before": expected,
        "after": [], "outcome": "error",
    }
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        observation["error"] = "Query deadline exhausted"
        return observation
    try:
        name = dns.name.from_text(owner)
        rtype = dns.rdatatype.from_text(kind)
        query = dns.message.make_query(name, rtype, dns.rdataclass.IN, want_dnssec=True)
        query.flags &= ~dns.flags.RD
        reply = dns.query.tcp(query, server, timeout=remaining)
        actual, evidence = _interpret(query, reply, zone, name, rtype, kind == "NS" and name != zone)
        observation.update(
            after=actual, outcome="match" if actual == expected else "changed", evidence=evidence,
        )
    except (dns.exception.Timeout, OSError):
        observation["transport_error"] = True
        observation["error"] = "DNS endpoint unreachable or timed out"
    except (dns.exception.DNSException, EOFError, ValueError):
        # Exception messages can carry untrusted DNS strings. Keep diagnostics
        # finite and generic; raw packet content never enters service summaries.
        observation["error"] = "Query failed, malformed reply, or authoritative evidence missing"
    return observation



def _overflow_change(observation: dict[str, Any]) -> dict[str, Any]:
    """Retain bounded positive evidence when full comparison output cannot fit.

    These summaries use a separate fixed limit so the normal output cap cannot
    erase a proven change. Hashes cover complete canonical arrays; samples do
    not claim to be complete data or an approval candidate.
    """
    def identity(records: list[Record]) -> str:
        data = json.dumps(records, ensure_ascii=True, separators=(",", ":")).encode()
        return hashlib.sha256(data).hexdigest()

    def sample(records: list[Record]) -> list[dict[str, Any]]:
        return [
            {"type": row[1], "ttl": row[2],
             "rdata": json.dumps(row[4], ensure_ascii=True)[:256]}
            for row in records[:3]
        ]

    before, after = observation["before"], observation["after"]
    return {
        "server": observation["server"], "owner": observation["owner"],
        "type": observation["type"],
        "before_types": sorted({row[1] for row in before}),
        "after_types": sorted({row[1] for row in after}),
        "before_hash": identity(before), "after_hash": identity(after),
        "before_sample": sample(before), "after_sample": sample(after),
    }


def probe_baseline(
    zone: str,
    records: list[Record],
    servers: list[str],
    *,
    deadline: float,
    limit: int = 20000,
    timeout: float = 2.0,
    concurrency: int = 8,
) -> dict[str, Any]:
    """Check all eligible baseline RRsets against each explicitly supplied server.

    checked counts usable match/change observations; attempted includes failures.
    complete covers eligible baseline pairs only, never unknown names, other
    types, excluded RRsets, or a complete authoritative zone.
    Root-level policy decides alert severity; this function never mutes changes.
    Caller must retain earlier anomalies when this run has missing evidence.
    A positive overflow_changed_count is proven change evidence despite the
    output limit; callers must preserve a critical overflow finding until a
    complete check or explicit baseline approval resolves it.
    """
    if not isinstance(servers, list) or not 1 <= len(servers) <= MAX_SERVERS:
        raise ValueError("Provide 1 to 128 authoritative IP addresses")
    addresses = []
    for server in servers:
        if not isinstance(server, str) or "%" in server:
            raise ValueError("Invalid authoritative IP address")
        normalized = str(ipaddress.ip_address(server))
        if normalized not in addresses:
            addresses.append(normalized)
    if type(limit) is not int or not 1 <= limit <= MAX_QUERIES:
        raise ValueError("Query limit out of range")
    if type(concurrency) is not int or not 1 <= concurrency <= 16:
        raise ValueError("Concurrency out of range")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0.05 <= timeout <= 10:
        raise ValueError("Query timeout out of range")
    if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError("Invalid query deadline")

    groups, excluded = _groups(zone, records)
    origin = dns.name.from_text(zone).canonicalize()
    expected_count = len(groups) * len(addresses)
    result: dict[str, Any] = {
        "checked": 0, "expected": expected_count, "attempted": 0, "complete": False,
        "observations": [], "failures": 0, "excluded": excluded[:MAX_EXCLUSION_DETAILS],
        "excluded_count": len(excluded), "output_limited": False,
        "overflow_changed_count": 0, "overflow_changes": [],
        "server_results": {server: {"checked": 0, "failed": 0} for server in addresses},
    }
    if expected_count == 0:
        return result

    # Interleave servers for every RRset. A dead first server never consumes
    # the whole budget before other nameservers have been probed.
    tasks = iter(
        (key, expected, server)
        for key, expected in groups.items()
        for server in addresses
    )
    pending: dict[Future, str] = {}
    scheduled = 0
    byte_count = 0
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="dns-zone") as pool:
        while pending or (scheduled < min(limit, expected_count) and time.monotonic() < deadline):
            while (
                len(pending) < concurrency and scheduled < min(limit, expected_count)
                and time.monotonic() < deadline and not result["output_limited"]
            ):
                key, expected, server = next(tasks)
                future = pool.submit(_probe_one, origin, key, expected, server, deadline, float(timeout))
                pending[future] = server
                scheduled += 1
            if not pending:
                break
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                server = pending.pop(future)
                observation = future.result()
                size = len(json.dumps(observation, ensure_ascii=True, separators=(",", ":")).encode())
                result["attempted"] += 1
                if byte_count + size > MAX_RESULT_BYTES:
                    result["output_limited"] = True
                    if observation["outcome"] == "changed":
                        result["overflow_changed_count"] += 1
                        if len(result["overflow_changes"]) < MAX_OVERFLOW_DETAILS:
                            result["overflow_changes"].append(_overflow_change(observation))
                    result["server_results"][server]["failed"] += 1
                    result["failures"] += 1
                    continue
                byte_count += size
                result["observations"].append(observation)
                if observation["outcome"] == "error":
                    result["failures"] += 1
                    result["server_results"][server]["failed"] += 1
                else:
                    result["checked"] += 1
                    result["server_results"][server]["checked"] += 1
            if result["output_limited"] and not pending:
                break
    result["observations"].sort(key=lambda row: (row["owner"], row["type"], row["server"]))
    result["complete"] = result["checked"] == expected_count and not result["output_limited"]
    return result
