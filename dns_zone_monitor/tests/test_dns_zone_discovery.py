"""Initial DNS discovery, exact Setup approvals, provenance and replay protection."""
from pathlib import Path
import copy
import sys
import time

import dns.flags
import dns.message
import dns.query
import dns.rcode
import dns.rdata
import dns.rrset
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src/dns_zone_monitor/libexec"))
import dns_zone_core as core
import dns_zone_discovery as discovery
import dns_zone_external as external
from test_dns_zone_external import BASE, ZONE, config, delegation, seed, snap, stored


def network(monkeypatch, *, text=BASE, disagreement=False, failed=False):
    """Return syntactically valid DNS wire answers; AXFR always fails."""
    known = snap(text)["records"]
    calls = []

    def tcp(query, where, **kwargs):
        assert not query.flags & dns.flags.RD
        assert kwargs["timeout"] > 0
        owner = query.question[0].name.canonicalize().to_text()
        kind = dns.rdatatype.to_text(query.question[0].rdtype)
        calls.append((where, owner, kind))
        if failed:
            raise OSError("test outage")
        response = dns.message.make_response(query)
        response.flags |= dns.flags.AA
        rows = [r for r in known if r[0] == owner and r[1] == kind]
        if not rows and kind != "CNAME":
            rows = [r for r in known if r[0] == owner and r[1] == "CNAME"]
        if disagreement and owner == "www.example.test." and kind == "A" and where.endswith(".54"):
            response.answer.append(dns.rrset.from_text(owner, 300, "IN", "A", "192.0.2.99"))
        elif rows:
            values = [dns.rdata.from_wire(dns.rdataclass.IN, dns.rdatatype.from_text(r[1]),
                                         bytes.fromhex(r[3]), 0, len(r[3])//2) for r in rows]
            response.answer.append(dns.rrset.from_rdata_list(query.question[0].name, rows[0][2], values))
        else:
            if not any(r[0] == owner for r in known):
                response.set_rcode(dns.rcode.NXDOMAIN)
            response.authority.append(dns.rrset.from_text(ZONE, 300, "IN", "SOA",
                "ns.example.test. hostmaster.example.test. 1 3600 600 86400 300"))
        return dns.message.from_wire(response.to_wire())

    def no_transfer(*args, **kwargs):
        raise ValueError("AXFR refused")

    monkeypatch.setattr(dns.query, "tcp", tcp)
    monkeypatch.setattr(core, "collect", no_transfer)
    # CT must not be invoked unless the operator opts in.
    monkeypatch.setattr(discovery, "ct_names", lambda *a: pytest.fail("unexpected third-party request"))
    return calls


def settings(**extra):
    return config(discovery_nsec=False, discovery_budget=5, **extra)


def test_initial_no_axfr_candidate_ui_approval_and_continuous_drift(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    calls = network(monkeypatch, text=BASE + 'custom._domainkey IN TXT "v=DKIM1; p=test"\nsecret IN A 192.0.2.88\n')
    first = core.poll(root, "monitor", settings(dkim_selectors=["custom"], discovery_names=["secret"]))
    candidate = first["candidate"]
    assert first["ok"] and first["baseline"]["state"] == 3
    assert first["coverage"]["state"] == 3
    assert stored(root)["approved"] is None
    assert candidate["completeness"] == "partial"
    assert any(r[0] == "custom._domainkey.example.test." and r[1] == "TXT" for r in candidate["records"])
    assert any(r[0] == "secret.example.test." for r in candidate["records"])
    assert any("Setup approval code: " + candidate["ui_token"] == d for d in first["baseline"]["details"])
    count = len(calls)
    repeated = core.poll(root, "monitor", settings())
    assert repeated["candidate"] == candidate
    assert len(calls) == count  # never silently restage the reviewed candidate
    # Merely supplying a code cannot silently accept partial coverage.
    blocked = core.poll(root, "monitor", settings(baseline_approval=candidate["ui_token"]))
    assert stored(root)["approved"] is None
    assert "explicit consent" in " ".join(blocked["baseline"]["details"])
    network(monkeypatch, text=BASE.replace("192.0.2.80", "192.0.2.81") +
            'custom._domainkey IN TXT "v=DKIM1; p=test"\nsecret IN A 192.0.2.88\n')
    accepted = core.poll(root, "monitor", settings(baseline_approval=candidate["ui_token"], allow_partial_baseline=True))
    assert accepted["ok"] and accepted["candidate"] is None
    assert accepted["inventory_source"] == "approved_partial_baseline"
    assert accepted["integrity"]["state"] == 2  # compare immediately, not to the changed DNS
    assert accepted["baseline"]["state"] == 1
    assert accepted["coverage"]["state"] == 1
    assert stored(root)["approved"]["hash"] == candidate["hash"]
    assert stored(root)["approved"]["completeness"] == "partial"
    assert any(item.get("via") == "setup" for item in stored(root)["history"] if item["event"] == "approval")
    # Same standing rule never re-approves or clears findings on later polls.
    for _ in range(2):
        again = core.poll(root, "monitor", settings(baseline_approval=candidate["ui_token"], allow_partial_baseline=True))
        assert again["integrity"]["state"] == 2
        assert stored(root)["approved"]["hash"] == candidate["hash"]
    network(monkeypatch, failed=True)
    outage = core.poll(root, "monitor", settings(baseline_approval=candidate["ui_token"], allow_partial_baseline=True))
    assert outage["integrity"]["state"] == 2
    assert outage["coverage"]["state"] == 3


def test_disagreement_is_not_a_consensus_candidate_record(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch, disagreement=True)
    first = core.poll(root, "monitor", settings(query_servers=["192.0.2.53", "192.0.2.54"]))
    assert first["ok"] and first["candidate"]["completeness"] == "partial"
    assert not any(r[0] == "www.example.test." and r[1] == "A" for r in first["candidate"]["records"])
    assert stored(root)["approval_candidate"]["discovery"]["conflicting_pairs"] > 0


def test_no_usable_soa_no_candidate(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch, failed=True)
    result = core.poll(root, "monitor", settings())
    assert result["ok"] and result["candidate"] is None
    assert result["integrity"]["state"] == 3
    assert stored(root)["approved"] is None


def test_complete_transfer_prioritized_over_partial_discovery(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    monkeypatch.setattr(core, "collect", lambda *a: snap())
    monkeypatch.setattr(external, "discover_records", lambda *a: pytest.fail("discovery is unnecessary"))
    first = core.poll(root, "monitor", settings())
    candidate = first["candidate"]
    assert candidate["completeness"] == "complete"
    assert candidate["hash"] == snap()["hash"]
    network(monkeypatch)
    approved = core.poll(root, "monitor", settings(baseline_approval=candidate["ui_token"]))
    assert approved["ok"] and approved["baseline"]["state"] == 0
    assert approved["inventory_source"] == "approved_baseline"
    assert approved["coverage"]["state"] == 1


def test_refresh_is_one_shot_and_old_token_cannot_approve_new_candidate(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    old = first["candidate"]["ui_token"]
    # A new staging request explicitly invalidates the earlier candidate.
    refreshed = core.poll(root, "monitor", settings(discovery_request="CHG-42"))
    new = refreshed["candidate"]["ui_token"]
    assert new != old
    blocked = core.poll(root, "monitor", settings(discovery_request="CHG-42", baseline_approval=old,
                                                allow_partial_baseline=True))
    assert blocked["candidate"]["ui_token"] == new
    assert stored(root)["approved"] is None
    accepted = core.poll(root, "monitor", settings(discovery_request="CHG-42", baseline_approval=new,
                                                 allow_partial_baseline=True))
    assert accepted["candidate"] is None
    assert stored(root)["approved"]["completeness"] == "partial"
    # A new refresh with same data requires a new token even after approval.
    next_candidate = core.poll(root, "monitor", settings(discovery_request="CHG-43", baseline_approval=new,
                                                       allow_partial_baseline=True))
    assert next_candidate["candidate"]["ui_token"] not in (new, old)
    assert stored(root)["approved"]["hash"] == refreshed["candidate"]["hash"]


def test_partial_does_not_replace_complete_reference(tmp_path, monkeypatch):
    root = seed(tmp_path)
    old = stored(root)["approved"]
    network(monkeypatch)
    result = core.poll(root, "monitor", settings(discovery_request="CHG-44"))
    assert result["ok"] and result["candidate"] is None
    assert "cannot be replaced" in " ".join(result["baseline"]["details"])
    assert stored(root)["approved"] == old


def test_private_file_stage_and_setup_approval(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    imports = core.private_dir(root / "imports")
    path = imports / "known.zone"
    path.write_text(BASE)
    path.chmod(0o600)
    network(monkeypatch)
    first = core.poll(root, "monitor", settings(discovery_request="trusted", reference_file="known"))
    assert first["candidate"]["completeness"] == "complete"
    assert first["candidate"]["provenance"] == "trusted-import:known"
    path.unlink()
    token = first["candidate"]["ui_token"]
    result = core.poll(root, "monitor", settings(discovery_request="trusted", reference_file="known",
                                               baseline_approval=token))
    assert result["baseline"]["state"] == 0
    assert result["integrity"]["state"] == 0


def test_ui_approval_cannot_cross_host_and_expired_code_rejected(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    token = core.poll(root, "monitor", settings())["candidate"]["ui_token"]
    other = core.poll(root, "another-host", settings(baseline_approval=token, allow_partial_baseline=True))
    assert other["candidate"]["ui_token"] != token
    with core.locked_state(root, "monitor", ZONE) as (path, state):
        state["approval_candidate"]["staged_at"] -= core.UI_APPROVAL_MAX_AGE + 1
        core.write_state(path, state)
    result = core.poll(root, "monitor", settings(baseline_approval=token, allow_partial_baseline=True))
    assert stored(root)["approved"] is None
    assert "expired" in " ".join(result["baseline"]["details"])


def test_delegation_setup_approval_is_separate_and_replay_safe(tmp_path, monkeypatch):
    root = seed(tmp_path)
    network(monkeypatch)
    monkeypatch.setattr(external, "discover_delegation", lambda *a, **k: delegation())
    first = core.poll(root, "monitor", settings(discover_authorities=True))
    token = first["delegation_candidate"]["ui_token"]
    result = core.poll(root, "monitor", settings(discover_authorities=True, delegation_approval=token))
    assert result["delegation"]["state"] == 0
    assert stored(root)["approved_delegation"]["ui_token"] == token
    monkeypatch.setattr(external, "discover_delegation", lambda *a, **k: delegation("192.0.2.54"))
    changed = core.poll(root, "monitor", settings(discover_authorities=True, delegation_approval=token))
    assert changed["delegation"]["state"] == 2
    assert changed["delegation_candidate"]["ui_token"] != token
    assert stored(root)["approved_delegation"]["ui_token"] == token


def test_nsec_hints_and_ct_only_feed_authoritative_discovery(tmp_path, monkeypatch):
    network(monkeypatch, text=BASE + 'ctname IN A 192.0.2.77\n_nsecname IN TXT "hinted"\n')
    monkeypatch.setattr(discovery, "ct_names", lambda *a: (["ctname.example.test.", "outside.invalid."], True))
    monkeypatch.setattr(discovery, "nsec_hints", lambda *a: ({"_nsecname.example.test.": {"TXT"}}, 1, True))
    candidate, report = discovery.discover_records(ZONE, ["192.0.2.53"],
        config(discovery_ct=True, discovery_nsec=True))
    assert candidate["completeness"] == "partial"
    assert report["nsec_cycle_observed"]
    assert any(r[0] == "ctname.example.test." for r in candidate["records"])
    assert any(r[0] == "_nsecname.example.test." for r in candidate["records"])


def test_nsec_wire_types_and_closed_cycle(monkeypatch):
    origin = dns.name.from_text(ZONE)
    def fake(origin, key, expected, server, deadline, timeout):
        name, kind = key
        following = "www.example.test." if name == ZONE else ZONE
        value = dns.rdata.from_text("IN", "NSEC", following + " A TXT RRSIG NSEC")
        row = core.record(dns.name.from_text(name), 300, value, origin)
        return {"outcome": "changed", "after": [row]}
    monkeypatch.setattr(discovery, "_probe_one", fake)
    hints, count, closed = discovery.nsec_hints(ZONE, "192.0.2.53", time.monotonic()+1, 0.1, 10)
    assert count == 2 and closed
    assert hints == {ZONE: {"A", "TXT"}, "www.example.test.": {"A", "TXT"}}


@pytest.mark.parametrize("extra", [
    {"discovery_names": ["other.invalid."]},
    {"discovery_types": ["ANY"]},
    {"dkim_selectors": ["a.b"]},
    {"baseline_approval": "not-a-token"},
    {"delegation_approval": "not-a-token"},
    {"reference_file": "file"},
    {"discovery_request": "../../bad"},
    {"discovery_ct": "true"},
    {"discovery_limit": 12001},
])
def test_config_rejects_bad_discovery_and_approval_options(extra):
    with pytest.raises(ValueError):
        config(**extra)


def test_partial_refresh_cannot_drop_unverified_previous_rrset(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    token = first["candidate"]["ui_token"]
    core.poll(root, "monitor", settings(baseline_approval=token, allow_partial_baseline=True))
    previous = stored(root)["approved"]
    network(monkeypatch)
    actual_tcp = dns.query.tcp

    def selective_timeout(query, where, **kwargs):
        if query.question[0].name.to_text() == "www.example.test." and query.question[0].rdtype == dns.rdatatype.A:
            raise OSError("test timeout")
        return actual_tcp(query, where, **kwargs)

    monkeypatch.setattr(dns.query, "tcp", selective_timeout)
    result = core.poll(root, "monitor", settings(discovery_request="refresh-with-outage"))
    assert result["ok"] and result["candidate"] is None
    assert "previously monitored RRset" in " ".join(result["baseline"]["details"])
    assert stored(root)["approved"] == previous


def test_partial_refresh_can_stage_proven_deletion_without_auto_approval(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    core.poll(root, "monitor", settings(baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True))
    previous = stored(root)["approved"]
    network(monkeypatch, text=BASE.replace("www IN A 192.0.2.80\n", ""))
    result = core.poll(root, "monitor", settings(discovery_request="review-deletion"))
    assert result["candidate"] is not None
    assert not any(r[0] == "www.example.test." for r in result["candidate"]["records"])
    assert stored(root)["approved"] == previous
    assert result["integrity"]["state"] == 2


def test_wildcard_ambiguity_is_not_mislabeled_as_an_explicit_record(monkeypatch):
    network(monkeypatch, text=BASE + '* IN A 192.0.2.66\n')
    actual_tcp = dns.query.tcp
    def synthesize(query, where, **kwargs):
        if query.question[0].name.to_text() == "vpn.example.test." and query.question[0].rdtype == dns.rdatatype.A:
            reply = dns.message.make_response(query)
            reply.flags |= dns.flags.AA
            reply.answer.append(dns.rrset.from_text("vpn.example.test.", 300, "IN", "A", "192.0.2.66"))
            return dns.message.from_wire(reply.to_wire())
        return actual_tcp(query, where, **kwargs)
    monkeypatch.setattr(dns.query, "tcp", synthesize)
    candidate, report = discovery.discover_records(ZONE, ["192.0.2.53"], settings())
    assert report["wildcard_ambiguous_pairs"] == 1
    assert any(r[0] == "*.example.test." for r in candidate["records"])
    assert not any(r[0] == "vpn.example.test." for r in candidate["records"])
    explicit, _ = discovery.discover_records(ZONE, ["192.0.2.53"], settings(discovery_names=["vpn"]))
    assert any(r[0] == "vpn.example.test." for r in explicit["records"])


def test_unreachable_secondary_can_stage_only_partial_reference(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    actual_tcp = dns.query.tcp
    def unreachable_ipv6(query, where, **kwargs):
        if where == "2001:db8::53":
            raise OSError("no IPv6 route")
        return actual_tcp(query, where, **kwargs)
    monkeypatch.setattr(dns.query, "tcp", unreachable_ipv6)
    result = core.poll(root, "monitor", settings(query_servers=["192.0.2.53", "2001:db8::53"]))
    assert result["ok"] and result["candidate"]["completeness"] == "partial"
    report = stored(root)["approval_candidate"]["discovery"]
    assert report["incomplete_pairs"] > 0
    assert report["server_evidence"]["2001:db8::53"]["failed"] > 0
    assert report["server_evidence"]["192.0.2.53"]["usable"] > 0
    assert stored(root)["approved"] is None


def test_disputed_answers_are_visible_and_cannot_be_approved(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch, disagreement=True)
    first = core.poll(root, "monitor", settings(query_servers=["192.0.2.53", "192.0.2.54"]))
    assert first["baseline"]["state"] == 2
    assert "www.example.test. A" in stored(root)["approval_candidate"]["discovery"]["conflict_samples"]
    result = core.poll(root, "monitor", settings(query_servers=["192.0.2.53", "192.0.2.54"],
        baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True))
    assert result["baseline"]["state"] == 2
    assert stored(root)["approved"] is None


@pytest.mark.parametrize("http_status,payload,expected", [
    (200, b'[{"name_value":"www.example.test\\n*.example.test\\noutside.invalid"}]', ["www.example.test."]),
    (302, b"[]", []),
    (200, b"not-json", []),
    (200, b'{"name_value":"www.example.test"}', []),
])
def test_ct_fixed_https_endpoint_no_redirect_and_in_zone_names(monkeypatch, http_status, payload, expected):
    import io
    calls = []
    class FakeResponse(io.BytesIO):
        status = http_status
        read1 = io.BytesIO.read
    class FakeConnection:
        sock = None
        def __init__(self, host, timeout):
            assert host == "crt.sh" and 0 < timeout <= 3
        def request(self, method, path, headers):
            calls.append((method, path))
            assert method == "GET" and path.startswith("/?q=")
        def getresponse(self):
            return FakeResponse(payload)
        def close(self):
            pass
    monkeypatch.setattr(discovery.http.client, "HTTPSConnection", FakeConnection)
    names, ok = discovery._ct_names_worker(ZONE, time.monotonic()+3)
    assert names == expected
    assert len(calls) == 1
    assert ok == bool(expected)


def test_partial_reapproval_retains_unreviewed_axfr_finding(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    core.poll(root, "monitor", settings(baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True))
    unknown = BASE + 'unlisted-host IN TXT "unreviewed"\n'
    network(monkeypatch, text=unknown)
    monkeypatch.setattr(core, "collect", lambda *a: snap(unknown))
    found = core.poll(root, "monitor", settings())
    assert found["integrity"]["state"] == 2
    assert any(c["owner"] == "unlisted-host.example.test."
               for c in stored(root)["snapshot_findings"]["axfr:192.0.2.53"]["changes"])
    # AXFR disappears and the undiscovered name is absent from the new candidate.
    network(monkeypatch, text=unknown)
    staged = core.poll(root, "monitor", settings(discovery_request="refresh-without-axfr"))
    assert staged["candidate"]["completeness"] == "partial"
    assert not any(r[0] == "unlisted-host.example.test." for r in staged["candidate"]["records"])
    accepted = core.poll(root, "monitor", settings(discovery_request="refresh-without-axfr",
        baseline_approval=staged["candidate"]["ui_token"], allow_partial_baseline=True))
    assert accepted["integrity"]["state"] == accepted["changes"]["state"] == 2
    assert "unlisted-host.example.test." in " ".join(accepted["changes"]["details"])
    # A later complete snapshot proves the unreviewed RRset disappeared.
    network(monkeypatch)
    monkeypatch.setattr(core, "collect", lambda *a: snap())
    recovered = core.poll(root, "monitor", settings(discovery_request="refresh-without-axfr"))
    assert recovered["integrity"]["state"] == 0


def test_partial_reapproval_clears_exact_reviewed_value_but_not_other_evidence(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    core.poll(root, "monitor", settings(baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True))
    modified = BASE.replace("192.0.2.80", "192.0.2.81")
    network(monkeypatch, text=modified)
    staged = core.poll(root, "monitor", settings(discovery_request="review-www"))
    assert staged["integrity"]["state"] == 2
    accepted = core.poll(root, "monitor", settings(discovery_request="review-www",
        baseline_approval=staged["candidate"]["ui_token"], allow_partial_baseline=True))
    assert accepted["integrity"]["state"] == 0


def test_partial_approval_preserves_unreviewable_overflow(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    network(monkeypatch)
    first = core.poll(root, "monitor", settings())
    core.poll(root, "monitor", settings(baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True))
    with core.locked_state(root, "monitor", ZONE) as (path, state):
        state["probe_overflow"] = {"state": 2, "summary": "Unreviewable direct findings", "at": int(time.time())}
        state["census_overflow"] = {"state": 2, "summary": "Unreviewable census findings", "at": int(time.time())}
        staged = core.put_candidate(state, dict(snap(), completeness="partial", provenance="test"), int(time.time()))
        core.approve_locked(state, staged["hash"], 300, int(time.time()), allow_partial=True, ui_token=staged["ui_token"])
        core.write_state(path, state)
    result = core.poll(root, "monitor", settings())
    assert result["integrity"]["state"] == 2
    assert stored(root)["probe_overflow"]["requires_complete_reference"]
    assert stored(root)["census_overflow"]["state"] == 2


def test_ct_process_deadline_covers_stalled_resolution_or_headers(tmp_path, monkeypatch):
    # A real child deliberately stalls before producing a response; a socket
    # timeout would be irrelevant here. It must be killed, not left running.
    worker = tmp_path / "stall.py"
    marker = tmp_path / "completed"
    worker.write_text("import time\nfrom pathlib import Path\ntime.sleep(1)\nPath(" +
                      repr(str(marker)) + ").write_text('not killed')\n")
    monkeypatch.setattr(discovery, "__file__", str(worker))
    start = time.monotonic()
    assert discovery.ct_names(ZONE, start + 0.15) == ([], False)
    assert time.monotonic() - start < 0.8
    time.sleep(1.05)
    assert not marker.exists()


def test_ct_process_fixed_argv_and_validates_worker_result(monkeypatch):
    from types import SimpleNamespace
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        assert argv[0] == sys.executable
        assert argv[2:4] == ["--ct-worker", ZONE]
        assert 0 < kwargs["timeout"] <= 3
        assert "shell" not in kwargs
        return SimpleNamespace(stdout=b'[["www.example.test."], true]')
    monkeypatch.setattr(discovery.subprocess, "run", run)
    assert discovery.ct_names(ZONE, time.monotonic() + 3) == (["www.example.test."], True)
    assert len(calls) == 1


@pytest.mark.parametrize("bound", ["records", "bytes"])
def test_partial_refresh_cannot_drop_positively_observed_seed_at_retention_limit(monkeypatch, bound):
    """A positive prior RRset must be present in the candidate, not merely queried."""
    original = snap()["records"]
    seed = [row for row in original if (row[0], row[1]) in {
        (ZONE, "SOA"), (ZONE, "NS"), ("www.example.test.", "A"),
    }]
    expanded = BASE.replace("www IN A 192.0.2.80\n",
        "".join(f"www IN A 192.0.2.{i}\n" for i in range(80, 90)))
    network(monkeypatch, text=expanded)
    monkeypatch.setattr(discovery, "DEFAULT_LABELS", ())
    monkeypatch.setattr(discovery, "DEFAULT_SELECTORS", ())
    monkeypatch.setattr(discovery, "DEFAULT_TYPES", ("SOA", "NS", "A"))
    if bound == "records":
        monkeypatch.setattr(core, "MAX_RECORDS", 2)
    else:
        apex = [row for row in seed if row[0] == ZONE]
        monkeypatch.setattr(core, "MAX_INPUT", len(core.encoded(apex)) + 32)
    result, report = discovery.discover_records(ZONE, ["192.0.2.53"], settings(), seed)
    assert report["bounded"]
    assert report["positive_pairs"] >= 3
    assert report["unverified_previous_pairs"] == 1
    assert result is None


def test_partial_refresh_retains_positive_alias_replacement(monkeypatch):
    """A positively proven CNAME substitution can be reviewed if actually retained."""
    seed = [row for row in snap()["records"] if (row[0], row[1]) in {
        (ZONE, "SOA"), (ZONE, "NS"), ("www.example.test.", "A"),
    }]
    network(monkeypatch, text=BASE.replace("www IN A 192.0.2.80", "www IN CNAME mail.example.test."))
    candidate, report = discovery.discover_records(ZONE, ["192.0.2.53"], settings(), seed)
    assert candidate is not None
    assert report["unverified_previous_pairs"] == 0
    assert any(row[:2] == ["www.example.test.", "CNAME"] for row in candidate["records"])
    assert not any(row[:2] == ["www.example.test.", "A"] for row in candidate["records"])


V4 = "192.0.2.53"
V6 = "2001:db8::53"


@pytest.mark.parametrize("policy,allowed,other", [("ipv4", V4, V6), ("ipv6", V6, V4)])
def test_family_filters_destinations_not_records(tmp_path, monkeypatch, policy, allowed, other):
    root = core.private_dir(tmp_path / "state")
    records = BASE + "ns IN AAAA 2001:db8::53\nwww IN AAAA 2001:db8::1\n"
    calls = network(monkeypatch, text=records)
    monkeypatch.setattr(core, "collect", lambda *a: pytest.fail("AXFR disabled"))
    options = dict(transport_policy=policy, transfer_policy="disabled",
                   query_servers=[V4, V6], sources=["axfr:" + other])
    first = core.poll(root, "monitor", settings(**options))
    assert {ip for ip, _, _ in calls} == {allowed}
    assert {row[1] for row in first["candidate"]["records"]} >= {"A", "AAAA"}
    assert first["collection"]["state"] == 0
    opts = settings(**options, baseline_approval=first["candidate"]["ui_token"], allow_partial_baseline=True)
    approved = core.poll(root, "monitor", opts)
    assert approved["policy"]["excluded"] == 1
    assert approved["availability"]["state"] == approved["integrity"]["state"] == 0
    assert approved["coverage"]["state"] == 1
    for new in (records.replace("::1", "::2"), BASE):
        calls = network(monkeypatch, text=new)
        changed = core.poll(root, "monitor", opts)
        assert changed["changes"]["state"] == changed["integrity"]["state"] == 2
        assert (allowed, "www.example.test.", "AAAA") in calls
        assert {ip for ip, _, _ in calls} == {allowed}
    network(monkeypatch, text=records)
    switched = settings(**dict(options, transport_policy="ipv6" if policy == "ipv4" else "ipv4"))
    assert core.poll(root, "monitor", switched)["changes"]["state"] == 2
    assert core.poll(root, "monitor", opts)["changes"]["state"] == 0


@pytest.mark.parametrize("fault,expected", [("timeout", 0), ("malformed", 2), ("partial", 2),
                                            ("unmapped", 2), ("different_ns", 2), ("both", 2)])
def test_best_effort_only_redundant_network_outages(tmp_path, monkeypatch, fault, expected):
    root = seed(tmp_path)
    network(monkeypatch)
    wire = dns.query.tcp
    parent = delegation()
    addresses = parent["addresses"]
    if fault == "different_ns":
        addresses["ns2.example.test."] = [V6]
        parent["ns"].append("ns2.example.test.")
    elif fault != "unmapped":
        addresses["ns.example.test."].append(V6)
    monkeypatch.setattr(external, "discover_delegation", lambda *a, **k: parent)

    def tcp(request, where, **kwargs):
        if where == V6 or fault == "both":
            if fault == "malformed":
                raise ValueError("invalid DNS message")
            if fault != "partial" or request.question[0].rdtype == dns.rdatatype.A:
                raise dns.exception.Timeout
        return wire(request, where, **kwargs)

    monkeypatch.setattr(dns.query, "tcp", tcp)
    result = core.poll(root, "monitor", settings(discover_authorities=True, query_servers=[V4, V6],
                                                 transport_policy="best_effort", transfer_policy="disabled"))
    assert result["availability"]["state"] == expected
    assert result["policy"]["redundant_outages"] == int(expected == 0)
    assert result["coverage"]["state"] == (1 if expected == 0 else 3)
    assert result["integrity"]["state"] == (0 if expected == 0 else 3)
    assert result["replication"]["state"] != 0
    assert core.poll(root, "monitor", settings(query_servers=[V4, V6]))["availability"]["state"] == 2
