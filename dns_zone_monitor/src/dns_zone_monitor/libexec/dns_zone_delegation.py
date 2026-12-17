"""Observe public DNS delegations without a recursive resolver or provider API.

The site-side collector follows DNS referrals from pinned IANA root hints,
compares every discovered parent authority, and resolves out-of-bailiwick NS
addresses through a separate iterative lookup. Replies are untrusted: names,
referrals, address destinations, response sizes, recursion and work are bounded.
The returned DS records are observations, not a DNSSEC validation result. This
module does not write state, approve changes or modify DNS.
"""
from __future__ import annotations

import ipaddress
import math
import time
from typing import Any

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rdataclass
import dns.rdatatype
import dns.rcode

# IANA https://www.iana.org/domains/root/servers, verified 2026-12-08.
# Runtime discovery makes no HTTP request. Hints are reviewed with the package.
ROOT_HINTS = {
    "a.root-servers.net.": ("198.41.0.4", "2001:503:ba3e::2:30"),
    "b.root-servers.net.": ("170.247.170.2", "2801:1b8:10::b"),
    "c.root-servers.net.": ("192.33.4.12", "2001:500:2::c"),
    "d.root-servers.net.": ("199.7.91.13", "2001:500:2d::d"),
    "e.root-servers.net.": ("192.203.230.10", "2001:500:a8::e"),
    "f.root-servers.net.": ("192.5.5.241", "2001:500:2f::f"),
    "g.root-servers.net.": ("192.112.36.4", "2001:500:12::d0d"),
    "h.root-servers.net.": ("198.97.190.53", "2001:500:1::53"),
    "i.root-servers.net.": ("192.36.148.17", "2001:7fe::53"),
    "j.root-servers.net.": ("192.58.128.30", "2001:503:c27::2:30"),
    "k.root-servers.net.": ("193.0.14.129", "2001:7fd::1"),
    "l.root-servers.net.": ("199.7.83.42", "2001:500:9f::42"),
    "m.root-servers.net.": ("202.12.27.33", "2001:dc3::35"),
}
MAX_QUERIES = 256
MAX_HOPS = 32
MAX_DEPTH = 12
MAX_SERVERS = 32
MAX_ADDRESSES = 16
MAX_REPLY_RECORDS = 2048
MAX_DETAILS = 30


class DiscoveryError(ValueError):
    """A DNS observation could not be established within its trust boundary."""


def _absolute(value: str) -> dns.name.Name:
    """Return a bounded canonical DNS name with no relative-name ambiguity."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise DiscoveryError("Invalid DNS name")
    name = dns.name.from_text(value, origin=dns.name.root).canonicalize()
    if len(name.to_wire()) > 255:
        raise DiscoveryError("DNS name is too long")
    return name


def _public_ip(value: str) -> str:
    """Prevent a malicious public referral from probing private site networks."""
    address = ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast or address.is_unspecified:
        raise DiscoveryError("Delegation points to a non-public address")
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        raise DiscoveryError("IPv4-mapped IPv6 destinations are not accepted")
    return address.compressed


def _ip_order(value: str) -> tuple[int, int]:
    address = ipaddress.ip_address(value)
    return address.version, int(address)


def _ns_names(rrset: Any) -> list[str]:
    names = sorted({item.target.canonicalize().to_text() for item in rrset})
    if not 1 <= len(names) <= MAX_SERVERS:
        raise DiscoveryError("Invalid nameserver count")
    return names


def _referral(reply: dns.message.Message, target: dns.name.Name,
              current: dns.name.Name) -> tuple[dns.name.Name, list[str]] | None:
    """Accept only strictly descending referrals that enclose the query name."""
    candidates = [rr for rr in reply.authority
                  if rr.rdclass == dns.rdataclass.IN and rr.rdtype == dns.rdatatype.NS
                  and rr.name != current and rr.name.is_subdomain(current)
                  and target.is_subdomain(rr.name)]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise DiscoveryError("Ambiguous DNS referral")
    rrset = candidates[0]
    return rrset.name.canonicalize(), _ns_names(rrset)


def _glue(reply: dns.message.Message, cut: dns.name.Name,
          names: list[str]) -> dict[str, list[str]]:
    """Use only advertised in-child NS addresses; ignore unrelated additional data."""
    answer: dict[str, set[str]] = {}
    for rrset in reply.additional:
        owner = rrset.name.canonicalize().to_text()
        if (owner not in names or not rrset.name.is_subdomain(cut)
                or rrset.rdclass != dns.rdataclass.IN
                or rrset.rdtype not in (dns.rdatatype.A, dns.rdatatype.AAAA)):
            continue
        for record in rrset:
            answer.setdefault(owner, set()).add(_public_ip(record.address))
        if len(answer[owner]) > MAX_ADDRESSES:
            raise DiscoveryError("Nameserver address limit exceeded")
    return {name: sorted(values, key=_ip_order) for name, values in sorted(answer.items())}


def _has_negative_soa(reply: dns.message.Message, current: dns.name.Name) -> bool:
    return bool(reply.flags & dns.flags.AA) and any(
        rr.rdclass == dns.rdataclass.IN and rr.rdtype == dns.rdatatype.SOA
        and rr.name.canonicalize() == current for rr in reply.authority
    )


def transport_allowed(address: str, policy: str) -> bool:
    """Restrict destinations only. Never filter DNS record content or glue."""
    ip = ipaddress.ip_address(address)
    if policy in ("strict", "best_effort"):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return False
    return policy == ("ipv4" if ip.version == 4 else "ipv6")


class _Walker:
    """A single bounded discovery transaction with an in-memory lookup cache."""

    def __init__(self, deadline: float, timeout: float,
                 roots: dict[str, tuple[str, ...]]) -> None:
        self.deadline = deadline
        self.timeout = timeout
        self.roots = roots
        self.transport_policy = "strict"
        self.queries = 0
        self.cache: dict[str, tuple[list[str], bool]] = {}
        self.active: set[str] = set()
        self.details: list[str] = []
        self.routing_complete = True

    def detail(self, message: str) -> None:
        """Keep diagnostics finite even when every authority fails."""
        if len(self.details) < MAX_DETAILS:
            self.details.append(message[:512])

    def query(self, address: str, name: dns.name.Name,
              rdtype: dns.rdatatype.RdataType) -> dns.message.Message:
        """Issue an RD=0 UDP query with bounded TCP fallback and exact matching."""
        address = _public_ip(address)
        if not transport_allowed(address, self.transport_policy):
            raise DiscoveryError("Destination excluded by transport policy")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.queries >= MAX_QUERIES:
            raise DiscoveryError("Delegation query/time budget exhausted")
        self.queries += 1
        request = dns.message.make_query(name, rdtype, want_dnssec=True, payload=1232)
        request.flags &= ~dns.flags.RD
        try:
            try:
                reply = dns.query.udp(request, address, timeout=min(self.timeout, remaining),
                                      ignore_unexpected=True, raise_on_truncation=True)
            except dns.message.Truncated:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0 or self.queries >= MAX_QUERIES:
                    raise DiscoveryError("Delegation query/time budget exhausted during TCP fallback")
                self.queries += 1
                reply = dns.query.tcp(request, address, timeout=min(self.timeout, remaining))
        except (dns.exception.DNSException, OSError, EOFError, ValueError) as exc:
            raise DiscoveryError(f"DNS query failed at {address} for {name.to_text()}") from exc
        if (not request.is_response(reply) or reply.flags & dns.flags.TC
                or sum(len(rr) for section in (reply.answer, reply.authority, reply.additional)
                       for rr in section) > MAX_REPLY_RECORDS):
            raise DiscoveryError("Malformed, truncated or oversized DNS response")
        if reply.rcode() not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
            raise DiscoveryError(f"DNS response {dns.rcode.to_text(reply.rcode())} at {address}")
        return reply

    def addresses(self, names: list[str], glue: dict[str, list[str]],
                  depth: int) -> dict[str, list[str]]:
        """Resolve every advertised NS; unresolved names remain in the mapping."""
        answer: dict[str, list[str]] = {}
        for name in names:
            if glue.get(name):
                answer[name] = glue[name]
                # A separately established in-bailiwick referral may bootstrap
                # later out-of-bailiwick lookups without repeating the hierarchy.
                self.cache.setdefault(name, (list(glue[name]), True))
                continue
            values, complete = self.resolve_address(name, depth + 1)
            answer[name] = values
            if not complete or not values:
                self.routing_complete = False
                self.detail(f"Nameserver address discovery incomplete for {name}")
        return answer

    def resolve_address(self, name: str, depth: int) -> tuple[list[str], bool]:
        """Resolve A and AAAA iteratively; NS aliases and circular paths fail closed."""
        if name in self.cache:
            return self.cache[name]
        if depth > MAX_DEPTH or name in self.active:
            self.detail(f"Circular or excessive nameserver address dependency: {name}")
            return [], False
        self.active.add(name)
        values: set[str] = set()
        complete = True
        try:
            for kind in (dns.rdatatype.A, dns.rdatatype.AAAA):
                try:
                    values.update(self.lookup(_absolute(name), kind, depth))
                except DiscoveryError as exc:
                    complete = False
                    self.detail(str(exc))
        finally:
            self.active.remove(name)
        if len(values) > MAX_ADDRESSES:
            raise DiscoveryError("Nameserver address limit exceeded")
        result = sorted(values, key=_ip_order), complete
        self.cache[name] = result
        return result

    def lookup(self, target: dns.name.Name, kind: dns.rdatatype.RdataType,
               depth: int) -> list[str]:
        """Follow strictly descending referrals for an NS host's address RRset."""
        current = dns.name.root
        servers: dict[str, Any] = self.roots
        for _hop in range(MAX_HOPS):
            selected: tuple[dns.message.Message, tuple[dns.name.Name, list[str]]] | None = None
            for addresses in servers.values():
                for address in addresses:
                    try:
                        reply = self.query(address, target, kind)
                        if reply.flags & dns.flags.AA:
                            matching = [rr for rr in reply.answer
                                        if rr.name.canonicalize() == target and rr.rdtype == kind
                                        and rr.rdclass == dns.rdataclass.IN]
                            if reply.rcode() == dns.rcode.NOERROR and matching:
                                return sorted({_public_ip(item.address) for rr in matching for item in rr}, key=_ip_order)
                            if any(rr.rdtype in (dns.rdatatype.CNAME, dns.rdatatype.DNAME)
                                   for rr in reply.answer):
                                raise DiscoveryError("Nameserver address is an alias")
                            if _has_negative_soa(reply, current):
                                return []
                        referral = _referral(reply, target, current)
                        if referral is None or reply.rcode() != dns.rcode.NOERROR:
                            raise DiscoveryError("Missing authoritative answer or advancing referral")
                        selected = reply, referral
                        break
                    except DiscoveryError:
                        continue
                if selected is not None:
                    break
            if selected is None:
                raise DiscoveryError(f"Cannot resolve nameserver address {target.to_text()}")
            reply, (cut, names) = selected
            servers = self.addresses(names, _glue(reply, cut, names), depth)
            if not any(servers.values()):
                raise DiscoveryError("Referral has no usable nameserver addresses")
            current = cut
        raise DiscoveryError("DNS referral depth limit exceeded")

    def parent(self, target: dns.name.Name) -> tuple[dns.name.Name, dict[str, Any],
                                                    str, dns.message.Message]:
        """Find the authority immediately above the requested delegation cut."""
        current = dns.name.root
        servers: dict[str, Any] = self.roots
        for _hop in range(MAX_HOPS):
            selected: tuple[str, dns.message.Message, tuple[dns.name.Name, list[str]]] | None = None
            for addresses in servers.values():
                for address in addresses:
                    try:
                        reply = self.query(address, target, dns.rdatatype.NS)
                        if reply.answer:
                            raise DiscoveryError("A child answer cannot establish its parent delegation")
                        referral = _referral(reply, target, current)
                        if referral is None or reply.rcode() != dns.rcode.NOERROR:
                            raise DiscoveryError("Target has no parent-side referral")
                        selected = address, reply, referral
                        break
                    except DiscoveryError as exc:
                        self.detail(str(exc))
                        continue
                if selected is not None:
                    break
            if selected is None:
                raise DiscoveryError("Unable to establish the target's parent delegation")
            address, reply, (cut, names) = selected
            if cut == target:
                return current, servers, address, reply
            servers = self.addresses(names, _glue(reply, cut, names), 0)
            if not any(servers.values()):
                raise DiscoveryError("Parent referral has no usable addresses")
            current = cut
        raise DiscoveryError("DNS referral depth limit exceeded")

    def parent_view(self, target: dns.name.Name, parent: dns.name.Name,
                    address: str, seed: dns.message.Message | None) -> dict[str, Any]:
        """Read NS/glue and parent-side DS separately, including explicit DS absence."""
        reply = seed if seed is not None else self.query(address, target, dns.rdatatype.NS)
        referral = _referral(reply, target, parent)
        if (reply.answer or reply.rcode() != dns.rcode.NOERROR
                or referral is None or referral[0] != target):
            raise DiscoveryError("Parent did not return the exact requested delegation")
        names = referral[1]
        view = {"ns": names, "ds": [], "glue": _glue(reply, target, names), "ds_complete": False}
        try:
            ds_reply = self.query(address, target, dns.rdatatype.DS)
            rrsets = [rr for rr in ds_reply.answer if rr.rdclass == dns.rdataclass.IN
                      and rr.rdtype == dns.rdatatype.DS and rr.name.canonicalize() == target]
            if ds_reply.rcode() != dns.rcode.NOERROR or not ds_reply.flags & dns.flags.AA:
                raise DiscoveryError("Parent DS response is not authoritative")
            if not rrsets and not _has_negative_soa(ds_reply, parent):
                raise DiscoveryError("Parent DS absence has no authoritative SOA")
            ds = sorted({record.to_text() for rr in rrsets for record in rr})
            if len(ds) > MAX_SERVERS:
                raise DiscoveryError("DS record limit exceeded")
            view.update(ds=ds, ds_complete=True)
        except DiscoveryError as exc:
            self.detail(f"Parent {address}: {exc}")
        return view



def discover_delegation(zone: str, deadline: float, *, query_timeout: float = 2.0,
                        transport_policy: str = "strict",
                        root_servers: tuple[str, ...] | list[str] | None = None) -> dict[str, Any]:
    """Observe a public zone's current parent delegation within a monotonic budget.

    ``ok`` means some usable parent evidence was obtained; ``complete`` additionally
    requires consistent NS/DS/glue from every discovered parent NS and resolved
    child NS addresses. Partial observations retain their union of targets so the
    caller can keep checking approved and newly observed destinations. DS presence
    or absence here is not cryptographic validation. Parent queries try one working
    address per NS identity; they do not prove every anycast instance or address.
    Caller-supplied root addresses are for explicit bootstrap/testing only.
    """
    result: dict[str, Any] = {
        "ok": False, "complete": False, "observed_at": int(time.time()),
        "ns": [], "ds": [], "glue": {}, "addresses": {}, "parent_servers": [],
        "parent_names": [], "parent_queried": 0, "parent_total": 0,
        "details": [], "queries": 0, "consistent": False, "ns_complete": False, "ds_complete": False,
    }
    walker = None
    try:
        target = _absolute(zone)
        if target == dns.name.root:
            raise DiscoveryError("The root zone has no parent delegation")
        if not math.isfinite(deadline) or not 0.1 <= query_timeout <= 10.0:
            raise DiscoveryError("Invalid delegation query budget")
        if root_servers is None:
            roots = ROOT_HINTS
        else:
            if not isinstance(root_servers, (list, tuple)) or not 1 <= len(root_servers) <= 26:
                raise DiscoveryError("Configure 1 to 26 bootstrap root addresses")
            values = [_public_ip(value) for value in root_servers]
            if len(set(values)) != len(values):
                raise DiscoveryError("Duplicate bootstrap root address")
            roots = {f"bootstrap-{index}": (value,) for index, value in enumerate(values)}
        walker = _Walker(deadline, float(query_timeout), roots)
        walker.transport_policy = transport_policy
        parent, servers, seed_address, seed = walker.parent(target)
        result["parent_names"] = sorted(servers)
        result["parent_total"] = len(servers)
        result["parent_zone"] = parent.to_text()
        views: list[dict[str, Any]] = []
        for name, addresses in servers.items():
            for address in addresses:
                try:
                    view = walker.parent_view(target, parent, address, seed if address == seed_address else None)
                    views.append(view)
                    result["parent_servers"].append(address)
                    break
                except DiscoveryError as exc:
                    walker.detail(f"Parent {name}: {exc}")
            else:
                walker.detail(f"No usable NS/DS response from parent {name}")
        if not views:
            raise DiscoveryError("No usable parent delegation observation")
        result["ok"] = True
        result["parent_queried"] = len(views)
        result["ns"] = sorted({name for view in views for name in view["ns"]})
        result["ds"] = sorted({value for view in views for value in view["ds"]})
        if len(result["ns"]) > MAX_SERVERS or len(result["ds"]) > MAX_SERVERS:
            raise DiscoveryError("Conflicting delegation exceeds bounds")
        result["glue"] = {
            name: sorted({address for view in views for address in view["glue"].get(name, [])}, key=_ip_order)
            for name in result["ns"] if any(name in view["glue"] for view in views)
        }
        if any(len(addresses) > MAX_ADDRESSES for addresses in result["glue"].values()):
            raise DiscoveryError("Conflicting glue exceeds bounds")
        ns_consistent = all((view["ns"], view["glue"]) == (views[0]["ns"], views[0]["glue"])
                            for view in views)
        ds_views = [view["ds"] for view in views if view["ds_complete"]]
        ds_consistent = all(value == ds_views[0] for value in ds_views) if ds_views else True
        result["consistent"] = ns_consistent and ds_consistent
        result["ns_complete"] = len(views) == len(servers) and ns_consistent
        result["ds_complete"] = len(ds_views) == len(servers) and ds_consistent
        result["addresses"] = walker.addresses(result["ns"], result["glue"], 0)
        result["complete"] = (result["ns_complete"] and result["ds_complete"]
                              and walker.routing_complete and all(result["addresses"].values()))
        if not result["consistent"]:
            walker.detail("Parent authorities disagree or have unequal NS/DS/glue coverage")
        if not result["complete"]:
            result["error"] = "Delegation observation is incomplete or inconsistent"
    except (DiscoveryError, dns.exception.DNSException, OSError, TypeError, ValueError) as exc:
        result["complete"] = False
        result["error"] = str(exc)[:512]
    if walker is not None:
        result["details"] = walker.details
        result["queries"] = walker.queries
    result["observed_at"] = int(time.time())
    return result
