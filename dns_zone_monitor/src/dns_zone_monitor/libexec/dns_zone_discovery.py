"""Bounded best-effort record discovery; DNS queries never certify a whole zone.

The observed candidate is not a trusted baseline. All positive RRsets must agree across usable endpoints; missing replies
are recorded as incomplete evidence. CT and NSEC are name/type hints only.
No third-party service is required; CT is explicitly opt-in.
"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlencode

import dns.exception
import dns.name
import dns.rdata
import dns.rdatatype
import dns.rdataclass

import dns_zone_core as core
from dns_zone_probe import _probe_one, NON_ZONE_TYPES, VOLATILE_TYPES

DEFAULT_TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "CAA", "NS", "SOA",
                 "SRV", "HTTPS", "SVCB", "NAPTR", "TLSA", "DNSKEY", "DS", "DNAME", "PTR")
DEFAULT_LABELS = ("www", "mail", "smtp", "imap", "pop", "autodiscover", "autoconfig",
                  "webmail", "vpn", "api", "ftp", "mta-sts", "_mta-sts", "_smtp._tls",
                  "_dmarc", "_acme-challenge", "_domainkey", "_sip._tcp", "_sips._tcp",
                  "_sip._tls", "_autodiscover._tcp", "_443._tcp", "_25._tcp.mail", "*")
DEFAULT_SELECTORS = ("default", "selector1", "selector2", "google", "k1", "s1", "s2")
MAX_NAMES = 256
MAX_CT_BYTES = 1024 * 1024
MAX_NSEC = 128
MAX_DISCOVERY_QUERIES = 12000


def within(value, origin):
    """Accept only canonical absolute in-zone DNS names."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    try:
        name = dns.name.from_text(value, origin=origin).canonicalize()
        if name.is_subdomain(origin) and name != dns.name.root:
            text = name.to_text()
            if all(33 <= ord(c) < 127 and c != "|" for c in text):
                return text
    except (ValueError, UnicodeError, dns.exception.DNSException):
        pass
    return None


def _ct_names_worker(zone, deadline):
    """Worker-only HTTPS operation; the parent bounds the entire process."""
    origin = dns.name.from_text(zone)
    remaining = min(3.0, deadline - time.monotonic())
    if remaining <= 0:
        return [], False
    conn = http.client.HTTPSConnection("crt.sh", timeout=remaining)
    try:
        conn.request("GET", "/?" + urlencode({"q": "%." + zone.rstrip("."), "output": "json"}),
                     headers={"Accept": "application/json", "User-Agent": "Checkmk-DNS-Zone-Monitor"})
        response = conn.getresponse()
        if response.status != 200:
            return [], False
        # A monotonic deadline limits repeated reads, including slow responses.
        chunks = bytearray()
        while len(chunks) <= MAX_CT_BYTES and time.monotonic() < deadline:
            if conn.sock is not None:
                conn.sock.settimeout(max(0.05, min(remaining, deadline - time.monotonic())))
            block = response.read1(min(65536, MAX_CT_BYTES + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        else:
            return [], False
        if len(chunks) > MAX_CT_BYTES:
            return [], False
        payload = json.loads(chunks)
        if not isinstance(payload, list):
            return [], False
        names = set()
        for item in payload:
            if not isinstance(item, dict) or not isinstance(item.get("name_value"), str):
                continue
            for raw in item["name_value"].splitlines():
                # Do not expand certificate wildcards to invented owner names.
                if "*" in raw:
                    continue
                name = within(raw.rstrip(".") + ".", origin)
                if name:
                    names.add(name)
                    if len(names) >= MAX_NAMES:
                        return sorted(names), False
        return sorted(names), True
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        return [], False
    finally:
        conn.close()


def ct_names(zone, deadline):
    """Bound DNS resolution, TCP/TLS, headers and body with a killable worker.

    A socket timeout alone is not an overall deadline. The worker is an
    installed local Python module, invoked with fixed argv and no shell;
    it emits only a bounded JSON list of canonical names.
    """
    remaining = min(3.0, deadline - time.monotonic())
    if remaining <= 0:
        return [], False
    try:
        # subprocess.run kills and reaps the child on TimeoutExpired.
        process = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--ct-worker",
             core.zone_name(zone), str(remaining)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=remaining, check=True,
        )
        if time.monotonic() > deadline or len(process.stdout) > MAX_CT_BYTES:
            return [], False
        names, complete = json.loads(process.stdout)
        if not isinstance(names, list) or type(complete) is not bool or len(names) > MAX_NAMES:
            return [], False
        origin = dns.name.from_text(zone)
        if any(within(name, origin) != name or "*" in name for name in names):
            return [], False
        return names, complete
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, dns.exception.DNSException):
        return [], False



def nsec_hints(zone, server, deadline, timeout, limit):
    """Walk classic NSEC links as hints, not authenticated enumeration."""
    origin = dns.name.from_text(zone)
    owner = zone
    visited = set()
    hints = {}
    attempted = 0
    for _ in range(min(MAX_NSEC, limit)):
        if owner in visited or time.monotonic() >= deadline:
            break
        visited.add(owner)
        attempted += 1
        row = _probe_one(origin, (owner, "NSEC"), [], server, deadline, timeout)
        exact = [r for r in row["after"] if r[0] == owner and r[1] == "NSEC"]
        if row["outcome"] == "error" or len(exact) != 1:
            break
        wire = bytes.fromhex(exact[0][3])
        data = dns.rdata.from_wire(dns.rdataclass.IN, dns.rdatatype.NSEC, wire, 0, len(wire))
        following = within(data.next.to_text(), origin)
        if not following:
            break
        types = set()
        for window, bitmap in data.windows:
            for index, value in enumerate(bitmap):
                for bit in range(8):
                    if value & (128 >> bit):
                        kind = dns.rdatatype.to_text(window * 256 + index * 8 + bit)
                        if kind not in NON_ZONE_TYPES | VOLATILE_TYPES and kind != "TYPE0":
                            types.add(kind)
        hints[owner] = set(sorted(types)[:64])
        if following == zone:
            return hints, attempted, True
        owner = following
    return hints, attempted, False


def record_targets(records, origin):
    """Follow in-zone DNS targets only as discovery hints, not recursive answers."""
    result = set()
    for _, kind, _, wire, _ in records:
        try:
            raw = bytes.fromhex(wire)
            data = dns.rdata.from_wire(dns.rdataclass.IN, dns.rdatatype.from_text(kind), raw, 0, len(raw))
            for attr in ("target", "exchange", "mname"):
                target = getattr(data, attr, None)
                if isinstance(target, dns.name.Name):
                    name = within(target.to_text(), origin)
                    if name:
                        result.add(name)
        except (ValueError, dns.exception.DNSException):
            continue
    return result


def discover_records(zone, servers, config, seed_records=()):
    """Collect consistent positive answers, retaining explicit discovery limits.

    A candidate includes only RRsets agreed by responding endpoints. Empty,
    failed, conflicting, omitted and wildcard-synthesized observations cannot
    prove completeness. Apex SOA and NS are mandatory for a useful candidate.
    """
    origin = dns.name.from_text(zone)
    deadline = time.monotonic() + config["discovery_budget"]
    limit = min(config["discovery_limit"], MAX_DISCOVERY_QUERIES)
    timeout = config["query_timeout"]
    names = {zone}
    names.update(within(label, origin) for label in DEFAULT_LABELS)
    names.update(within(selector + "._domainkey", origin)
                 for selector in DEFAULT_SELECTORS + tuple(config["dkim_selectors"]))
    names.update(config["discovery_names"])
    names.update(r[0] for r in seed_records)
    names.discard(None)
    extra_types = set(config["discovery_types"])
    extra_types.update(r[1] for r in seed_records if r[1] not in VOLATILE_TYPES)
    all_types = set(DEFAULT_TYPES) | extra_types
    hints = {}
    attempted = 0
    ct_ok = None
    nsec_closed = False
    if config["discovery_nsec"] and servers:
        hints, attempted, nsec_closed = nsec_hints(
            zone, servers[0], min(deadline, time.monotonic()+min(4, config["discovery_budget"]/4)),
            timeout, limit)
        names.update(name for name in hints if within(name, origin) == name)
    if config["discovery_ct"] and time.monotonic() < deadline:
        ct, ct_ok = ct_names(zone, min(deadline, time.monotonic()+3))
        names.update(name for name in ct if within(name, origin) == name)
    omitted = len(names) > MAX_NAMES
    # Prioritize the apex and operator names, then common service names.
    priority = [zone] + config["discovery_names"] + [within(label, origin) for label in DEFAULT_LABELS]
    names = list(dict.fromkeys([n for n in priority if n in names] + sorted(names)))[:MAX_NAMES]
    done = set()
    seed_keys = {(r[0], r[1]) for r in seed_records if r[1] not in VOLATILE_TYPES}
    # Store only bounded identities, not duplicate RRset payloads. A successful
    # query is conclusive only if its positive answer survives final retention.
    seed_evidence = {}
    records = {}
    failures = conflicts = negatives = 0
    incomplete_pairs = 0
    conflict_samples = []
    server_evidence = {server: {"usable": 0, "failed": 0} for server in servers}
    positive = 0
    retained_bytes = retained_records = 0

    def query_pair(key):
        owner, kind = key
        responses = [_probe_one(origin, key, [], server, deadline, timeout) for server in servers]
        usable = [r for r in responses if r["outcome"] != "error"]
        evidence = [(r["server"], r["outcome"] != "error") for r in responses]
        if not usable:
            return "error", [], evidence
        if len({core.digest(r["after"]) for r in usable}) != 1:
            return "conflict", [], evidence
        actual = usable[0]["after"]
        if not actual:
            return ("negative" if len(usable) == len(servers) else "incomplete-negative"), [], evidence
        if any(r[0] != owner or r[1] not in (kind, "CNAME") for r in actual):
            return "error", [], evidence
        if len(core.encoded(actual)) > 512 * 1024:
            return "error", [], evidence
        return "positive", actual, evidence

    # Bounded batches; keep at most eight live futures and count the full cost
    # across endpoints before scheduling. New target names are checked in rounds.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="dns-discovery") as pool:
        for _round in range(3):
            if not servers:
                break
            tasks = [(owner, kind) for owner in names
                     for kind in sorted(all_types | hints.get(owner, set()),
                                        key=lambda k: (k not in ("SOA", "NS", "A", "AAAA", "MX", "TXT", "CNAME"), k))
                     if (owner, kind) not in done and kind not in VOLATILE_TYPES | NON_ZONE_TYPES]
            iterator = iter(tasks)
            pending = {}
            exhausted = False
            while pending or not exhausted:
                while not exhausted and len(pending) < 8:
                    if attempted + len(servers) > limit or time.monotonic() >= deadline:
                        omitted = True
                        exhausted = True
                        break
                    key = next(iterator, None)
                    if key is None:
                        exhausted = True
                        break
                    attempted += len(servers)
                    done.add(key)
                    pending[pool.submit(query_pair, key)] = key
                if not pending:
                    break
                ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    key = pending.pop(future)
                    outcome, actual, evidence = future.result()
                    all_usable = all(usable for _, usable in evidence)
                    if not all_usable:
                        incomplete_pairs += 1
                    for server, usable in evidence:
                        server_evidence[server]["usable" if usable else "failed"] += 1
                    if key in seed_keys and all_usable:
                        if outcome == "negative":
                            seed_evidence[key] = None
                        elif outcome == "positive":
                            seed_evidence[key] = ((actual[0][0], actual[0][1]), core.digest(actual))
                    if outcome == "error":
                        failures += 1
                    elif outcome == "conflict":
                        conflicts += 1
                        if len(conflict_samples) < core.MAX_DETAIL:
                            conflict_samples.append(f"{key[0]} {key[1]}")
                    elif outcome == "negative":
                        negatives += 1
                    elif outcome == "incomplete-negative":
                        failures += 1
                    else:
                        positive += 1
                        # Multiple queries can find the same alias. Do not retain
                        # contradictory observations of a single owner/type.
                        identity = (actual[0][0], actual[0][1])
                        if identity in records and records[identity] != actual:
                            previous = records[identity]
                            if previous is not None:
                                retained_bytes -= len(core.encoded(previous))
                                retained_records -= len(previous)
                            records[identity] = None
                            conflicts += 1
                            if len(conflict_samples) < core.MAX_DETAIL:
                                conflict_samples.append(f"{identity[0]} {identity[1]}")
                        elif identity not in records:
                            size = len(core.encoded(actual))
                            if retained_bytes + size > core.MAX_INPUT or retained_records + len(actual) > core.MAX_RECORDS:
                                omitted = True
                                exhausted = True
                                continue
                            records[identity] = actual
                            retained_bytes += size
                            retained_records += len(actual)
            values = [r for group in records.values() if group for r in group]
            added = sorted(record_targets(values, origin) - set(names))
            if not added:
                break
            if len(names) + len(added) > MAX_NAMES:
                omitted = True
            names.extend(added[:MAX_NAMES-len(names)])
            if _round == 2:
                omitted = True
    # For inferred names a value identical to an observed literal wildcard
    # at the same parent may be synthesized. Exclude that ambiguity unless
    # the operator supplied the name, it was previously monitored, or NSEC
    # provided an independent hint. This is not a general wildcard proof.
    explicit = {zone, *config["discovery_names"], *(r[0] for r in seed_records), *hints}
    ambiguous = 0
    for (owner, kind), group in list(records.items()):
        if not group or owner in explicit or owner.startswith("*."):
            continue
        name = dns.name.from_text(owner)
        wildcard = "*." + name.parent().to_text()
        wildcard_group = records.get((wildcard, kind))
        if wildcard_group and [r[1:] for r in group] == [r[1:] for r in wildcard_group]:
            records.pop((owner, kind))
            ambiguous += 1
    conclusive_seed_keys = set()
    for key, evidence in seed_evidence.items():
        if evidence is None:
            # A negative reply must not contradict a retained positive RRset.
            if not records.get(key):
                conclusive_seed_keys.add(key)
            continue
        identity, observed_hash = evidence
        retained = records.get(identity)
        # Includes positive CNAME substitutions: the exact replacement must
        # actually be represented in the reviewable candidate.
        if retained and core.digest(retained) == observed_hash:
            conclusive_seed_keys.add(key)
    inconclusive = seed_keys - conclusive_seed_keys
    # A formerly monitored RRset cannot silently vanish from a refreshed
    # partial reference because a request was omitted, refused, disputed,
    # or its positive answer could not be retained within the resource bound.
    summary = {"names": len(names), "queries": attempted, "positive_pairs": positive,
               "negative_pairs": negatives, "failed_pairs": failures, "conflicting_pairs": conflicts,
               "bounded": omitted, "nsec_cycle_observed": nsec_closed, "ct_ok": ct_ok,
               "wildcard_ambiguous_pairs": ambiguous, "unverified_previous_pairs": len(inconclusive),
               "endpoints": sorted(servers), "incomplete_pairs": incomplete_pairs,
               "server_evidence": server_evidence, "conflict_samples": sorted(conflict_samples)}
    values = sorted(r for group in records.values() if group for r in group)
    if inconclusive or not records.get((zone, "SOA")) or not records.get((zone, "NS")):
        return None, summary
    if len(values) > core.MAX_RECORDS or len(core.encoded(values)) > core.MAX_INPUT:
        summary["bounded"] = True
        return None, summary
    return {"hash": core.digest(values), "records": values, "completeness": "partial",
            "provenance": "authoritative-discovery", "discovery": summary}, summary


if __name__ == "__main__":
    # Private bounded subprocess entry point; no external command or URL
    # is accepted. A parent-side deadline covers even a stalled resolver.
    if len(sys.argv) != 4 or sys.argv[1] != "--ct-worker":
        raise SystemExit(2)
    duration = float(sys.argv[3])
    if not 0 < duration <= 3:
        raise SystemExit(2)
    zone = core.zone_name(sys.argv[2])
    print(json.dumps(_ct_names_worker(zone, time.monotonic() + duration), ensure_ascii=True))
