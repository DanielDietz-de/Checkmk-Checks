"""Synthetic root, parent and child DNS replies exercise the delegation boundary.

All DNS transport is monkeypatched; these fixtures never contact the listed
public addresses. Public-unicast fixtures preserve the destination security gate.
"""
import importlib.util
from pathlib import Path
import time

import dns.exception
import dns.flags
import dns.message
import dns.rdatatype
import dns.rcode
import dns.rrset
import pytest

MODULE = Path(__file__).parents[1] / "src/dns_zone_monitor/libexec/dns_zone_delegation.py"
spec = importlib.util.spec_from_file_location("dns_zone_delegation_tested", MODULE)
delegation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delegation)
ROOT = "198.41.0.4"
PARENT_A = "192.5.6.30"
PARENT_B = "192.33.14.30"
OTHER_PARENT = "208.67.222.222"
CHILD_A = "8.8.8.8"
CHILD_B = "1.1.1.1"
EXTERNAL = "9.9.9.9"
ZONE = "example.test."


def rr(name, kind, *values):
    return dns.rrset.from_text(name, 300, "IN", kind, *values)


def referral(request, cut, names, glue):
    reply = dns.message.make_response(request)
    reply.authority.append(rr(cut, "NS", *names))
    for name, addresses in glue.items():
        for address in addresses:
            reply.additional.append(rr(name, "AAAA" if ":" in address else "A", address))
    return reply


def negative(request, zone, rcode=dns.rcode.NOERROR):
    reply = dns.message.make_response(request)
    reply.flags |= dns.flags.AA
    reply.set_rcode(rcode)
    reply.authority.append(rr(zone, "SOA", f"ns.{zone} hostmaster.{zone} 1 3600 600 86400 300"))
    return reply


class FakeDns:
    """A deterministic synthetic DNS hierarchy with configurable failure modes."""

    def __init__(self):
        self.calls = []
        self.unreachable = set()
        self.external = False
        self.external_alias = False
        self.external_unresolved = False
        self.ds_fail = False
        self.ds_mismatch = False
        self.ds_nxdomain = False
        self.ns_mismatch = False
        self.private_glue = False
        self.no_progress = False
        self.bad_question = False

    def __call__(self, request, where, **kwargs):
        assert not request.flags & dns.flags.RD
        assert 0 < kwargs["timeout"] <= 2.0
        name = request.question[0].name.to_text()
        kind = request.question[0].rdtype
        self.calls.append((where, name, kind))
        if where in self.unreachable:
            raise dns.exception.Timeout
        if self.bad_question:
            return dns.message.make_response(dns.message.make_query("unrelated.test.", "A"))
        if where == ROOT and name.endswith(".net."):
            return referral(request, "net.", ["ns.net."], {"ns.net.": [OTHER_PARENT]})
        if where == ROOT or self.no_progress:
            return referral(request, "test.", ["ns1.test.", "ns2.test."],
                            {"ns1.test.": [PARENT_A], "ns2.test.": [PARENT_B]})
        if where == OTHER_PARENT:
            if self.external_unresolved:
                raise dns.exception.Timeout
            if self.external_alias:
                reply = negative(request, "net.")
                reply.answer.append(rr(name, "CNAME", "alias.external.net."))
                return reply
            if kind == dns.rdatatype.AAAA:
                return negative(request, "net.")
            reply = dns.message.make_response(request)
            reply.flags |= dns.flags.AA
            reply.answer.append(rr(name, "A", EXTERNAL))
            return reply
        assert where in (PARENT_A, PARENT_B)
        if kind == dns.rdatatype.NS:
            if self.external:
                # This untrusted additional address is outside the child zone and
                # must never be treated as glue or used as a query destination.
                return referral(request, ZONE, ["ns.external.net."],
                                {"ns.external.net.": ["127.0.0.1"]})
            names = ["ns1.example.test.", "ns2.example.test."]
            glue = {names[0]: ["127.0.0.1" if self.private_glue else CHILD_A], names[1]: [CHILD_B]}
            if self.ns_mismatch and where == PARENT_B:
                names = [names[0]]
                glue = {names[0]: [CHILD_A]}
            return referral(request, ZONE, names, glue)
        assert kind == dns.rdatatype.DS
        if self.ds_fail:
            raise dns.exception.Timeout
        if self.ds_nxdomain:
            return negative(request, "test.", dns.rcode.NXDOMAIN)
        reply = negative(request, "test.")
        if self.ds_mismatch:
            tag = 12345 if where == PARENT_A else 23456
            reply.answer.append(rr(ZONE, "DS", f"{tag} 13 2 " + "01" * 32))
        return reply


@pytest.fixture
def fake(monkeypatch):
    dns = FakeDns()
    monkeypatch.setattr(delegation.dns.query, "udp", dns)
    monkeypatch.setattr(delegation.dns.query, "tcp", dns)
    return dns


def discover():
    return delegation.discover_delegation(ZONE, time.monotonic() + 10, root_servers=[ROOT])


def test_iterates_from_root_and_compares_every_parent(fake):
    result = discover()
    assert result["ok"] and result["complete"] and result["consistent"]
    assert result["parent_queried"] == result["parent_total"] == 2
    assert set(result["parent_servers"]) == {PARENT_A, PARENT_B}
    assert result["ds_complete"] and result["ds"] == []
    assert result["ns"] == ["ns1.example.test.", "ns2.example.test."]
    assert result["addresses"] == result["glue"] == {
        "ns1.example.test.": [CHILD_A], "ns2.example.test.": [CHILD_B],
    }
    assert result["queries"] == len(fake.calls) == 5


def test_unreachable_parent_is_incomplete_but_preserves_targets(fake):
    fake.unreachable.add(PARENT_B)
    result = discover()
    assert result["ok"] and not result["complete"]
    assert result["parent_queried"] == 1
    assert not result["ds_complete"]
    assert result["addresses"]["ns1.example.test."] == [CHILD_A]


def test_inconsistent_ns_is_not_approved_as_complete(fake):
    fake.ns_mismatch = True
    result = discover()
    assert result["ok"] and not result["complete"] and not result["consistent"]
    assert not result["ns_complete"]
    assert "ns2.example.test." in result["addresses"]


def test_conflicting_ds_keeps_both_observations(fake):
    fake.ds_mismatch = True
    result = discover()
    assert not result["complete"] and not result["consistent"]
    assert not result["ds_complete"] and len(result["ds"]) == 2


def test_ds_failure_does_not_hide_changed_nameservers(fake):
    fake.ds_fail = True
    result = discover()
    assert result["ok"] and result["ns_complete"]
    assert not result["complete"] and not result["ds_complete"]
    assert result["addresses"]["ns2.example.test."] == [CHILD_B]
    assert any("DNS query failed" in item for item in result["details"])


def test_ds_nxdomain_is_not_conflated_with_no_ds(fake):
    fake.ds_nxdomain = True
    result = discover()
    assert result["ok"] and not result["complete"] and not result["ds_complete"]


def test_out_of_bailiwick_additional_is_ignored_and_address_is_iterated(fake):
    fake.external = True
    result = discover()
    assert result["complete"] and result["glue"] == {}
    assert result["addresses"] == {"ns.external.net.": [EXTERNAL]}
    assert (ROOT, "ns.external.net.", dns.rdatatype.A) in fake.calls
    assert (OTHER_PARENT, "ns.external.net.", dns.rdatatype.AAAA) in fake.calls
    assert not any(where == "127.0.0.1" for where, _, _ in fake.calls)


def test_unresolved_nameserver_stays_visible_and_incomplete(fake):
    fake.external = True
    fake.external_unresolved = True
    result = discover()
    assert result["ok"] and not result["complete"]
    assert result["addresses"] == {"ns.external.net.": []}


def test_ns_address_alias_is_not_followed(fake):
    fake.external = True
    fake.external_alias = True
    result = discover()
    assert result["ok"] and not result["complete"]
    assert not any(name == "alias.external.net." for _, name, _ in fake.calls)


def test_private_in_bailiwick_glue_is_rejected(fake):
    fake.private_glue = True
    result = discover()
    assert not result["ok"] and not result["complete"]
    assert all(where != "127.0.0.1" for where, _, _ in fake.calls)


def test_non_advancing_referral_cannot_loop(fake):
    fake.no_progress = True
    result = discover()
    assert not result["complete"] and not result["ok"]
    assert len(fake.calls) <= 3


def test_unrelated_response_is_rejected(fake):
    fake.bad_question = True
    result = discover()
    assert not result["ok"]


def test_expired_budget_makes_no_query(fake):
    result = delegation.discover_delegation(ZONE, time.monotonic() - 1, root_servers=[ROOT])
    assert not result["ok"] and result["queries"] == 0 and not fake.calls


def test_query_limit_is_fail_closed(fake, monkeypatch):
    monkeypatch.setattr(delegation, "MAX_QUERIES", 2)
    result = discover()
    assert result["queries"] <= 2
    assert not result["complete"]


def test_udp_truncation_uses_tcp_with_same_rd_zero_query(fake, monkeypatch):
    calls = []
    def truncated(request, address, **kwargs):
        calls.append((request, address))
        raise dns.message.Truncated
    monkeypatch.setattr(delegation.dns.query, "udp", truncated)
    result = discover()
    assert result["complete"]
    assert len(calls) == len(fake.calls) == 5
    assert result["queries"] == 10


@pytest.mark.parametrize("value", ["127.0.0.1", "192.168.1.1", "::1", "224.0.0.1", "::ffff:8.8.8.8"])
def test_private_or_special_bootstrap_is_rejected(fake, value):
    result = delegation.discover_delegation(ZONE, time.monotonic()+1, root_servers=[value])
    assert not result["ok"] and not fake.calls


def test_root_hints_match_reviewed_iana_b_root():
    assert delegation.ROOT_HINTS["b.root-servers.net."] == ("170.247.170.2", "2801:1b8:10::b")


def test_ipv4_only_walk_preserves_aaaa_lookup(fake):
    fake.external = True
    result = delegation.discover_delegation(ZONE, time.monotonic() + 10,
        transport_policy="ipv4", root_servers=["2001:503:ba3e::2:30", ROOT])
    assert result["complete"]
    assert all(":" not in address for address, _, _ in fake.calls)
    assert any(kind == dns.rdatatype.AAAA for _, _, kind in fake.calls)
    fake.calls.clear()
    result = delegation.discover_delegation(ZONE, time.monotonic() + 10,
        transport_policy="ipv6", root_servers=[ROOT])
    assert not result["complete"] and not fake.calls
