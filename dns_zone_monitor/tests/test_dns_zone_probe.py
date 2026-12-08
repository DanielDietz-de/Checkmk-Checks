"""Synthetic DNS protocol tests for independent approved-baseline probing."""
import importlib.util
from pathlib import Path
import socket
import struct
import threading
import time

import dns.flags
import dns.message
import dns.name
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.rrset
import pytest

MODULE = Path(__file__).parents[1] / "src/dns_zone_monitor/libexec/dns_zone_probe.py"
spec = importlib.util.spec_from_file_location("dns_zone_probe_test_impl", MODULE)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
ZONE = "example.test."
SERVER = "192.0.2.53"
SECOND = "192.0.2.54"
SOA = "ns.example.test. hostmaster.example.test. 1 3600 600 86400 300"


def rr(owner="www.example.test.", kind="A", text="192.0.2.10", ttl=300):
    return dns.rrset.from_text(owner, ttl, "IN", kind, text)


def canonical(*rrsets):
    return sorted(probe._canonical_record(item.name, item.ttl, data) for item in rrsets for data in item)


def response(query, *, answer=(), authority=(), aa=True, rcode=dns.rcode.NOERROR):
    reply = dns.message.make_response(query)
    if aa:
        reply.flags |= dns.flags.AA
    reply.set_rcode(rcode)
    reply.answer.extend(answer)
    reply.authority.extend(authority)
    return reply


def run(monkeypatch, fn, records=None, servers=None, **options):
    monkeypatch.setattr(probe.dns.query, "tcp", fn)
    return probe.probe_baseline(
        ZONE, canonical(rr()) if records is None else records,
        [SERVER] if servers is None else servers,
        deadline=options.pop("deadline", time.monotonic() + 5), **options,
    )


def test_known_rrsets_all_servers_and_extra_members(monkeypatch):
    queries = []
    baseline = canonical(rr(), rr(text="192.0.2.11"))
    def query(q, server, timeout):
        queries.append((q, server))
        answer = dns.rrset.from_text("WWW.EXAMPLE.TEST.", 300, "IN", "A", "192.0.2.11", "192.0.2.10")
        if server == SECOND:
            answer.add(dns.rdata.from_text("IN", "A", "192.0.2.12"))
        return response(q, answer=[answer])
    result = run(monkeypatch, query, baseline, [SERVER, SECOND])
    assert result["expected"] == result["checked"] == 2
    assert result["complete"]
    assert {row["outcome"] for row in result["observations"]} == {"match", "changed"}
    assert all(not q.flags & dns.flags.RD for q, _ in queries)
    assert all(q.ednsflags & dns.flags.DO for q, _ in queries)
    assert len(result["observations"][1]["after"]) == 3


def test_ttl_is_part_of_baseline(monkeypatch):
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[rr(ttl=301)]))
    assert result["observations"][0]["outcome"] == "changed"


@pytest.mark.parametrize("rcode", [dns.rcode.NXDOMAIN, dns.rcode.NOERROR])
def test_authoritative_negative_requires_zone_soa(monkeypatch, rcode):
    result = run(monkeypatch, lambda q, *a, **k: response(
        q, authority=[rr(ZONE, "SOA", SOA)], rcode=rcode))
    assert result["complete"]
    assert result["observations"][0]["outcome"] == "changed"
    assert result["observations"][0]["after"] == []
    assert result["observations"][0]["evidence"] in {"NXDOMAIN", "NODATA"}


@pytest.mark.parametrize("wrong_soa", [None, rr("test.", "SOA", SOA)])
def test_negative_without_exact_zone_soa_is_unknown(monkeypatch, wrong_soa):
    result = run(monkeypatch, lambda q, *a, **k: response(
        q, authority=[] if wrong_soa is None else [wrong_soa], rcode=dns.rcode.NXDOMAIN))
    assert not result["complete"]
    assert result["failures"] == 1
    assert result["checked"] == 0
    assert result["observations"][0]["outcome"] == "error"


def test_cached_data_and_servfail_do_not_mean_deletion(monkeypatch):
    for kwargs in ({"aa": False, "answer": [rr()]}, {"rcode": dns.rcode.SERVFAIL}):
        result = run(monkeypatch, lambda q, *a, **k: response(q, **kwargs))
        assert not result["complete"]
        assert result["observations"][0]["outcome"] == "error"


def test_cname_takeover_does_not_follow_target(monkeypatch):
    calls = []
    def query(q, *a, **k):
        calls.append(q.question[0].name.to_text())
        return response(q, answer=[rr(kind="CNAME", text="attacker.invalid.")], rcode=dns.rcode.NXDOMAIN)
    result = run(monkeypatch, query)
    assert calls == ["www.example.test."]
    observed = result["observations"][0]
    assert observed["outcome"] == "changed"
    assert observed["after"][0][1] == "CNAME"
    assert observed["after"][0][4] == "attacker.invalid."


def test_baseline_cname_case_is_canonical(monkeypatch):
    result = run(
        monkeypatch, lambda q, *a, **k: response(q, answer=[rr(kind="CNAME", text="MAIL.EXAMPLE.TEST.")]),
        canonical(rr(kind="CNAME", text="mail.example.test.")))
    assert result["observations"][0]["outcome"] == "match"


def test_opaque_unknown_type_is_compared(monkeypatch):
    record = rr(kind="TYPE65280", text=r"\# 3 abcdef")
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[record]), canonical(record))
    assert result["complete"]
    assert result["observations"][0]["outcome"] == "match"


def test_parent_delegation_ns_referral_and_ds_are_queryable(monkeypatch):
    child = "sub.example.test."
    ns = rr(child, "NS", "ns.sub.example.test.")
    ds = rr(child, "DS", "1234 13 2 " + "aa" * 32)
    glue = rr("ns.sub.example.test.", "A", "192.0.2.9")
    def query(q, *a, **k):
        if q.question[0].rdtype == dns.rdatatype.NS:
            return response(q, authority=[ns], aa=False)
        return response(q, answer=[ds])
    result = run(monkeypatch, query, canonical(ns, ds, glue))
    assert result["expected"] == result["checked"] == 2
    assert result["complete"]
    assert result["excluded_count"] == 1
    assert "glue" in result["excluded"][0]
    assert all(row["outcome"] == "match" for row in result["observations"])


def test_child_authoritative_ns_does_not_prove_parent_delegation(monkeypatch):
    record = rr("sub.example.test.", "NS", "ns.sub.example.test.")
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[record]), canonical(record))
    assert not result["complete"]
    assert result["observations"][0]["outcome"] == "error"


def test_dnssec_proof_and_below_dname_are_explicit_exclusions(monkeypatch):
    dname = rr("alias.example.test.", "DNAME", "elsewhere.example.")
    below = rr("www.alias.example.test.")
    nsec = rr(ZONE, "NSEC", "www.example.test. A NS SOA NSEC RRSIG")
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[dname]), canonical(dname, below, nsec))
    assert result["checked"] == result["expected"] == 1
    assert result["excluded_count"] == 2
    assert any("DNAME" in item for item in result["excluded"])
    assert any("DNSSEC" in item for item in result["excluded"])


@pytest.mark.parametrize("fault", ["wrong_id", "truncated", "conflict", "wrong_question", "nxpositive", "ttls"])
def test_malformed_answers_cannot_be_accepted(monkeypatch, fault):
    def query(q, *a, **k):
        answer = [rr()]
        reply = response(q, answer=answer)
        if fault == "wrong_id":
            reply.id ^= 1
        elif fault == "truncated":
            reply.flags |= dns.flags.TC
        elif fault == "conflict":
            reply.answer.append(rr(kind="CNAME", text="attacker.invalid."))
        elif fault == "wrong_question":
            reply.question = [dns.rrset.from_text("elsewhere.test.", 0, "IN", "A", "192.0.2.2")]
        elif fault == "nxpositive":
            reply.set_rcode(dns.rcode.NXDOMAIN)
        else:
            reply.answer.append(rr(ttl=301))
        return reply
    result = run(monkeypatch, query)
    assert not result["complete"]
    assert result["observations"][0]["outcome"] == "error"


def test_query_failure_keeps_successful_server_evidence(monkeypatch):
    def query(q, server, **kwargs):
        if server == SERVER:
            raise TimeoutError("do not expose this string")
        return response(q, answer=[rr(text="192.0.2.99")])
    result = run(monkeypatch, query, servers=[SERVER, SECOND])
    assert result["attempted"] == 2 and result["checked"] == 1
    assert not result["complete"]
    assert result["failures"] == 1
    assert result["server_results"][SERVER]["failed"] == 1
    assert result["observations"][1]["outcome"] == "changed"
    assert "expose" not in str(result)


def test_limit_and_deadline_never_claim_complete_coverage(monkeypatch):
    def query(q, *args, **kwargs):
        return response(q, answer=[rr()])
    result = run(monkeypatch, query, servers=[SERVER, SECOND], limit=1)
    assert result["checked"] == 1 and result["expected"] == 2
    assert not result["complete"]
    expired = run(monkeypatch, query, deadline=time.monotonic() - 1)
    assert expired["expected"] == 1 and expired["attempted"] == 0
    assert not expired["complete"]


def test_result_cap_is_reported_as_missing_evidence(monkeypatch):
    monkeypatch.setattr(probe, "MAX_RESULT_BYTES", 10)
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[rr()]))
    assert result["output_limited"]
    assert result["checked"] == 0 and not result["complete"]


@pytest.mark.parametrize("kwargs", [
    {"servers": ["not-an-address"]}, {"limit": 0}, {"limit": 200001}, {"timeout": float("inf")},
    {"deadline": float("nan")}, {"concurrency": 17},
    {"records": canonical(rr("elsewhere.invalid."))}, {"records": [["www.example.test.", "ANY", 300, "", ""]]},
])
def test_untrusted_configuration_and_baseline_rejected(monkeypatch, kwargs):
    with pytest.raises((ValueError, dns.exception.DNSException)):
        run(monkeypatch, lambda *a, **k: None, **kwargs)


def test_real_tcp_exchange_has_no_recursion(monkeypatch):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    raw_tcp = dns.query.tcp
    errors = []
    def serve():
        try:
            with listener:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(3)
                    stream = connection.makefile("rb")
                    length = struct.unpack("!H", stream.read(2))[0]
                    q = dns.message.from_wire(stream.read(length))
                    assert not q.flags & dns.flags.RD
                    packet = response(q, answer=[rr()]).to_wire()
                    connection.sendall(struct.pack("!H", len(packet)) + packet)
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    result = run(monkeypatch, lambda q, server, **kwargs: raw_tcp(q, server, port=port, **kwargs),
                 servers=["127.0.0.1"])
    worker.join(timeout=3)
    assert not errors and not worker.is_alive()
    assert result["complete"] and result["observations"][0]["outcome"] == "match"


def test_unrelated_positive_data_cannot_be_a_negative_proof(monkeypatch):
    result = run(monkeypatch, lambda q, *a, **k: response(
        q, answer=[rr("unrelated.example.test.")], authority=[rr(ZONE, "SOA", SOA)]))
    assert not result["complete"]
    assert result["observations"][0]["outcome"] == "error"


def test_signed_owner_with_different_covered_ttls_is_not_rejected(monkeypatch):
    address = rr(ttl=300)
    text = rr(kind="TXT", text='"approved"', ttl=600)
    a_signature = rr(kind="RRSIG", ttl=300,
                     text="A 8 3 300 20301201000000 20261201000000 12345 example.test. AQAB")
    txt_signature = rr(kind="RRSIG", ttl=600,
                       text="TXT 8 3 600 20301201000000 20261201000000 12345 example.test. AQAB")
    def query(q, *a, **k):
        assert q.question[0].rdtype != dns.rdatatype.RRSIG
        return response(q, answer=[text if q.question[0].rdtype == dns.rdatatype.TXT else address])
    result = run(monkeypatch, query, canonical(address, text, a_signature, txt_signature))
    assert result["checked"] == result["expected"] == 2
    assert result["complete"] and result["excluded_count"] == 1
    assert all(item["outcome"] == "match" for item in result["observations"])


def test_output_overflow_retains_cname_change_evidence(monkeypatch):
    monkeypatch.setattr(probe, "MAX_RESULT_BYTES", 10)
    result = run(monkeypatch, lambda q, *a, **k: response(
        q, answer=[rr(kind="CNAME", text="attacker.invalid.")]))
    assert result["output_limited"] and not result["complete"]
    assert result["observations"] == []
    assert result["overflow_changed_count"] == 1
    evidence = result["overflow_changes"][0]
    assert evidence["server"] == SERVER
    assert evidence["owner"] == "www.example.test."
    assert evidence["type"] == "A"
    assert evidence["before_types"] == ["A"] and evidence["after_types"] == ["CNAME"]
    assert len(evidence["before_hash"]) == len(evidence["after_hash"]) == 64
    assert evidence["before_hash"] != evidence["after_hash"]
    assert "attacker.invalid." in evidence["after_sample"][0]["rdata"]


def test_overflow_details_are_bounded_but_positive_count_is_retained(monkeypatch):
    monkeypatch.setattr(probe, "MAX_RESULT_BYTES", 10)
    monkeypatch.setattr(probe, "MAX_OVERFLOW_DETAILS", 1)
    result = run(monkeypatch, lambda q, *a, **k: response(q, answer=[rr(text="192.0.2.99")]),
                 servers=[SERVER, SECOND])
    assert result["overflow_changed_count"] == 2
    assert len(result["overflow_changes"]) == 1
    assert not result["complete"]
