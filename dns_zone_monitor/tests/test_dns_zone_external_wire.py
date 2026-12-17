"""End-to-end external DNS monitoring against a real loopback TCP authority.

Only destination ports are redirected. Baseline staging, explicit approval,
DNS query/AXFR encoding and parsing, failed-transfer handling, comparisons,
state updates and restoration use the actual package code.
"""
from __future__ import annotations

import importlib.util
import socketserver
from pathlib import Path
import struct
import sys
import threading

import dns.flags
import dns.message
import dns.query
import dns.rcode
import dns.rdatatype
import dns.rrset
import pytest

LIBEXEC = Path(__file__).parents[1] / "src/dns_zone_monitor/libexec"
ZONE = "example.test."
BASELINE = """$ORIGIN example.test.
$TTL 300
@ IN SOA ns.example.test. hostmaster.example.test. 1 3600 600 86400 300
@ IN NS ns.example.test.
ns IN A 127.0.0.1
mail IN A 192.0.2.10
www IN A 192.0.2.20
@ IN MX 10 mail.example.test.
"""


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def _read_frame(connection):
    stream = connection.makefile("rb")
    header = stream.read(2)
    if len(header) != 2:
        raise EOFError("Missing DNS TCP frame header")
    size = struct.unpack("!H", header)[0]
    payload = stream.read(size)
    if len(payload) != size:
        raise EOFError("Truncated DNS TCP frame")
    return dns.message.from_wire(payload)


class _AuthorityHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(2)
            query = _read_frame(self.request)
            qname = query.question[0].name.canonicalize().to_text()
            qtype = query.question[0].rdtype
            with self.server.state_lock:
                mode = self.server.mode
                self.server.queries.append((qname, qtype, bool(query.flags & dns.flags.RD)))
            if mode == "dropped":
                return
            reply = dns.message.make_response(query)
            if qtype == dns.rdatatype.AXFR:
                reply.set_rcode(dns.rcode.REFUSED)
            else:
                reply.flags |= dns.flags.AA
                if qtype == dns.rdatatype.SOA:
                    value = "ns.example.test. hostmaster.example.test. 2 3600 600 86400 300"
                elif qtype == dns.rdatatype.NS:
                    value = "ns.example.test."
                elif qtype == dns.rdatatype.MX:
                    value = ("10 attacker.invalid." if mode == "tampered" else "10 mail.example.test.")
                elif qname == "ns.example.test.":
                    value = "127.0.0.1"
                elif qname == "mail.example.test.":
                    value = "192.0.2.10"
                elif qname == "www.example.test." and mode == "alias":
                    qtype = dns.rdatatype.CNAME
                    value = "attacker.invalid."
                else:
                    value = "192.0.2.99" if mode == "tampered" else "192.0.2.20"
                reply.answer.append(dns.rrset.from_text(qname, 300, "IN", qtype, value))
            packet = reply.to_wire()
            self.request.sendall(struct.pack("!H", len(packet)) + packet)
        except (BrokenPipeError, ConnectionResetError):
            # A bounded collector may close a connection at its deadline.
            return
        except Exception as exc:
            with self.server.state_lock:
                self.server.errors.append(exc)


@pytest.fixture
def wire_environment(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LIBEXEC))
    # Temporary aliases isolate this test's mutable module hooks from the
    # package tests' collector modules and are restored by pytest afterwards.
    core = _load_module("dns_zone_wire_core", LIBEXEC / "dns_zone_core.py")
    monkeypatch.setitem(sys.modules, "dns_zone_core", core)
    external = _load_module("dns_zone_wire_external", LIBEXEC / "dns_zone_external.py")
    monkeypatch.setitem(sys.modules, "dns_zone_external", external)

    class Authority(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = Authority(("127.0.0.1", 0), _AuthorityHandler)
    server.mode = "healthy"
    server.queries = []
    server.errors = []
    server.state_lock = threading.Lock()
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    original_tcp, original_xfr = dns.query.tcp, dns.query.xfr
    port = server.server_address[1]

    def tcp(query, where, *args, **kwargs):
        assert where == "127.0.0.1"
        kwargs["port"] = port
        return original_tcp(query, where, *args, **kwargs)

    def xfr(where, zone, *args, **kwargs):
        assert where == "127.0.0.1"
        kwargs["port"] = port
        return original_xfr(where, zone, *args, **kwargs)

    monkeypatch.setattr(dns.query, "tcp", tcp)
    monkeypatch.setattr(dns.query, "xfr", xfr)
    root = core.private_dir(tmp_path / "state")
    imports = core.private_dir(root / "imports")
    fixture = imports / "known-good.zone"
    fixture.write_text(BASELINE)
    fixture.chmod(0o600)
    candidate = core.stage_baseline(root, "wire-test", ZONE, "known-good")
    core.approve(root, "wire-test", ZONE, candidate["hash"], 300)
    config = core.validate_config({"zones": [{
        "zone": ZONE, "mode": "external", "discover_authorities": False,
        "query_servers": ["127.0.0.1"], "sources": ["axfr:127.0.0.1"],
        "query_budget": 5, "query_timeout": 0.2, "collect_budget": 1,
        "resolution_limit": 100,
    }]})[0]
    try:
        yield core, external, root, server, config, candidate
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert server.errors == []


def test_axfr_refusal_never_gates_tamper_detection_or_recovery(wire_environment):
    core, external, root, authority, config, candidate = wire_environment
    with core.locked_state(root, "wire-test", ZONE) as (_, state):
        original_baseline = core.encoded(state["approved"])

    # SOA serial progresses from 1 to 2 on every response. This alone must not
    # raise the direct baseline-integrity alarm.
    healthy = external.poll_external(root, "wire-test", config)
    assert healthy["ok"]
    assert healthy["collection"]["state"] == 1
    assert healthy["coverage"]["state"] == 1
    assert not healthy["coverage"]["full_zone"]
    assert healthy["resolution"]["state"] == healthy["integrity"]["state"] == 0
    assert healthy["coverage"]["checked"] == healthy["coverage"]["expected"] == 6

    authority.mode = "tampered"
    tampered = external.poll_external(root, "wire-test", config)
    assert tampered["ok"]
    assert tampered["collection"]["state"] == 1
    assert tampered["resolution"]["state"] == tampered["integrity"]["state"] == 2
    assert tampered["changes"]["state"] == 2
    assert "attacker.invalid." in str(tampered["changes"]["details"])
    assert "192.0.2.99" in str(tampered["changes"]["details"])

    # An immediate connection close produces genuine DNS transport failure.
    # The previously observed mismatches must remain critical rather than
    # being replaced by an apparently clean empty comparison.
    authority.mode = "dropped"
    outage = external.poll_external(root, "wire-test", config)
    assert outage["ok"]
    assert outage["resolution"]["state"] == outage["integrity"]["state"] == 2
    assert outage["availability"]["state"] == 2
    assert outage["coverage"]["state"] == 3
    assert outage["coverage"]["checked"] == 0

    authority.mode = "healthy"
    recovered = external.poll_external(root, "wire-test", config)
    assert recovered["ok"]
    assert recovered["resolution"]["state"] == recovered["integrity"]["state"] == 0
    assert recovered["changes"]["state"] == 0
    assert recovered["collection"]["state"] == 1
    with core.locked_state(root, "wire-test", ZONE) as (_, state):
        assert core.encoded(state["approved"]) == original_baseline
        assert state["approved"]["hash"] == candidate["hash"]
        assert any(item["event"] == "query-change" for item in state["history"])
        assert any(item["event"] == "query-restored" for item in state["history"])
    assert sum(kind == dns.rdatatype.AXFR for _, kind, _ in authority.queries) == 4
    assert all(not rd for _, kind, rd in authority.queries if kind != dns.rdatatype.AXFR)


def test_cname_takeover_is_not_hidden_by_muted_a_type(wire_environment):
    core, external, root, authority, config, candidate = wire_environment
    config["muted_types"] = ["A"]
    authority.mode = "alias"
    result = external.poll_external(root, "wire-test", config)
    assert result["ok"]
    assert result["collection"]["state"] == 1
    assert result["resolution"]["state"] == result["integrity"]["state"] == 2
    assert "attacker.invalid." in str(result["changes"]["details"])
    assert all(name != "attacker.invalid." for name, _, _ in authority.queries)
    with core.locked_state(root, "wire-test", ZONE) as (_, state):
        assert state["approved"]["hash"] == candidate["hash"]


def test_output_limit_cannot_hide_critical_wire_evidence(wire_environment, monkeypatch):
    core, external, root, authority, config, candidate = wire_environment
    monkeypatch.setitem(external.probe_baseline.__globals__, "MAX_RESULT_BYTES", 10)
    authority.mode = "tampered"
    limited = external.poll_external(root, "wire-test", config)
    assert limited["ok"]
    assert limited["coverage"]["state"] == 3
    assert limited["changes"]["state"] == limited["integrity"]["state"] == 2

    authority.mode = "dropped"
    outage = external.poll_external(root, "wire-test", config)
    assert outage["ok"]
    assert outage["changes"]["state"] == outage["integrity"]["state"] == 2
    with core.locked_state(root, "wire-test", ZONE) as (_, state):
        assert state["approved"]["hash"] == candidate["hash"]


def test_real_refusal_across_transfer_policies(wire_environment):
    core, external, root, authority, config, candidate = wire_environment
    for policy, expected in (("optional", 0), ("required", 2), ("disabled", 0)):
        result = external.poll_external(root, "wire-test", dict(config, transfer_policy=policy))
        assert result["collection"]["state"] == expected, result["collection"]
        assert result["coverage"]["state"] == 1
        assert result["integrity"]["state"] == 0
    assert sum(kind == dns.rdatatype.AXFR for _, kind, _ in authority.queries) == 2
