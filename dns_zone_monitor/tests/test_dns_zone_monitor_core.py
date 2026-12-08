"""Test snapshot identity and baseline behavior with synthetic DNS data."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import time

import pytest

import dns.zone as dns_zone
AGENT = Path(__file__).parents[1] / "src/dns_zone_monitor/libexec/agent_dns_zone_monitor"
loader = importlib.machinery.SourceFileLoader("dns_zone_monitor_core", str(AGENT))
spec = importlib.util.spec_from_loader(loader.name, loader)
module = importlib.util.module_from_spec(spec)
loader.exec_module(module)

ZONE = "example.test."
BASE = """$ORIGIN example.test.
$TTL 300
@ IN SOA ns.example.test. hostmaster.example.test. 1 3600 600 86400 300
@ IN NS ns.example.test.
ns IN A 192.0.2.53
www IN A 192.0.2.1
www IN A 192.0.2.2
alias IN CNAME WWW.EXAMPLE.TEST.
unknown IN TYPE65280 \\# 2 abcd
"""


def snap(text=BASE):
    return module.snapshot(ZONE, dns_zone.from_text(text, origin=ZONE, relativize=False))


def test_canonical_identity_and_unknown_type():
    a = snap()
    b = snap(BASE.replace("WWW.EXAMPLE.TEST.", "www.example.test.").replace("www IN A 192.0.2.1\nwww IN A 192.0.2.2", "www IN A 192.0.2.2\nwww IN A 192.0.2.1"))
    assert a == b
    assert any(r[1] == "TYPE65280" for r in a["records"])


def test_changes_ttl_and_serial():
    a, b = snap(), snap(BASE.replace("1 3600", "2 3600").replace("www IN A", "www 600 IN A"))
    changes = module.diff(a["records"], b["records"])
    assert len(changes) == 2
    assert module.severity(next(x for x in changes if x["type"] == "SOA"), {}) == 0
    change = next(x for x in changes if x["type"] == "A")
    assert module.severity(change, {"muted": ["www.*"]}) == 0
    assert module.severity(change, {"muted": ["www.*"], "protected": ["www.*"]}) == 2


def test_approval_and_history(tmp_path):
    root = module.private_dir(tmp_path / "state")
    now = int(time.time())
    first = snap()
    with module.locked_state(root, "host", ZONE) as (path, state):
        assert module.observe(state, first, {}, now, True)["state"] == 1
        module.write_state(path, state)
    with pytest.raises(ValueError):
        module.approve(root, "host", ZONE, "0" * 64, 300)
    module.approve(root, "host", ZONE, first["hash"], 300)
    second = snap(BASE.replace("192.0.2.1", "192.0.2.10"))
    with module.locked_state(root, "host", ZONE) as (path, state):
        assert module.observe(state, second, {}, now, True)["state"] == 1
        assert state["approved"]["hash"] == first["hash"]
        count = len(state["history"])
        module.observe(state, second, {}, now, True)
        assert len(state["history"]) == count
        module.write_state(path, state)


def test_failed_source_preserves_state(tmp_path, monkeypatch):
    root = module.private_dir(tmp_path / "state")
    config = module.validate_config({"zones": [{"zone": ZONE, "sources": ["axfr:192.0.2.1", "axfr:192.0.2.2"]}]})[0]
    monkeypatch.setattr(module, "collect", lambda *args: snap())
    assert module.poll(root, "host", config, time.monotonic() + 5)["ok"]
    before = json.loads(next(root.glob("*.json")).read_bytes())
    def fail(source, *args):
        if source.endswith(".2"):
            raise ValueError("failed")
        return snap(BASE.replace("192.0.2.1", "192.0.2.10"))
    monkeypatch.setattr(module, "collect", fail)
    assert not module.poll(root, "host", config, time.monotonic() + 5)["ok"]
    after = json.loads(next(root.glob("*.json")).read_bytes())
    for key in ("approved", "current", "history"):
        assert before[key] == after[key]
    assert not after["last_attempt_ok"]
    with pytest.raises(ValueError):
        module.approve(root, "host", ZONE, before["current"]["hash"], 300)


def test_bounds_and_file_security(tmp_path):
    with pytest.raises(ValueError):
        module.validate_config({"zones": [{"zone": ZONE, "sources": ["file:../../etc/passwd"]}]})
    with pytest.raises(ValueError):
        module.validate_config({"zones": [{"zone": ZONE, "sources": []}]})
    root = module.private_dir(tmp_path / "state")
    imports = module.private_dir(root / "imports")
    export = imports / "sample.zone"
    export.write_text(BASE)
    export.chmod(0o600)
    assert module.collect("file:sample", ZONE, root, None, 300, time.monotonic()+5) == snap()
    export.chmod(0o644)
    with pytest.raises(ValueError):
        module.collect("file:sample", ZONE, root, None, 300, time.monotonic()+5)



def test_real_tcp_axfr_and_truncated_transfer(tmp_path, monkeypatch):
    import socket
    import struct
    import threading
    import dns.message
    import dns.rrset

    real_xfr = module.dns.query.xfr

    def transfer(truncated):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        errors = []

        def serve():
            try:
                with listener:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(3)
                        reader = conn.makefile("rb")
                        length = struct.unpack("!H", reader.read(2))[0]
                        query = dns.message.from_wire(reader.read(length))
                        reply = dns.message.make_response(query)
                        reply.flags |= module.dns.flags.AA
                        soa = dns.rrset.from_text(ZONE, 300, "IN", "SOA",
                                                 "ns.example.test. hostmaster.example.test. 1 3600 600 86400 300")
                        reply.answer.extend([soa, dns.rrset.from_text(ZONE, 300, "IN", "NS", "ns.example.test."),
                                             dns.rrset.from_text("ns.example.test.", 300, "IN", "A", "192.0.2.53")])
                        if not truncated:
                            reply.answer.append(soa)
                        wire = reply.to_wire()
                        conn.sendall(struct.pack("!H", len(wire)) + wire)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=serve)
        worker.start()
        monkeypatch.setattr(module.dns.query, "xfr", lambda *a, **kw: real_xfr(*a, port=port, **kw))
        try:
            if truncated:
                with pytest.raises((module.dns.exception.DNSException, EOFError, OSError, ValueError)):
                    module.collect_axfr(ZONE, "127.0.0.1", tmp_path, None, time.monotonic()+5)
            else:
                result = module.collect_axfr(ZONE, "127.0.0.1", tmp_path, None, time.monotonic()+5)
                assert len(result["records"]) == 3
        finally:
            worker.join(timeout=4)
        assert not errors

    transfer(False)
    transfer(True)


def test_persisted_integrity_detects_modified_records(tmp_path):
    root = module.private_dir(tmp_path / "state")
    with module.locked_state(root, "host", ZONE) as (path, state):
        module.observe(state, snap(), {}, int(time.time()), True)
        state["current"]["records"].pop()
        module.write_state(path, state)
    with pytest.raises(ValueError, match="identity"):
        with module.locked_state(root, "host", ZONE):
            pass
