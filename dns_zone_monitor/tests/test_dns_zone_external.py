"""Regression tests for provider-independent orchestration and trusted reference state."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

import dns.exception
import dns.zone
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src/dns_zone_monitor/libexec"))
import dns_zone_core as core
import dns_zone_external as external

ZONE = "example.test."
BASE = """$ORIGIN example.test.
$TTL 300
@ IN SOA ns.example.test. hostmaster.example.test. 1 3600 600 86400 300
@ IN NS ns.example.test.
@ IN MX 10 mail.example.test.
@ IN TXT "v=spf1 -all"
ns IN A 192.0.2.53
mail IN A 192.0.2.25
www IN A 192.0.2.80
"""


def snap(text=BASE):
    return core.snapshot(ZONE, dns.zone.from_text(text, origin=ZONE, relativize=False))


def config(**extra):
    return core.validate_config({"zones": [{
        "zone": ZONE, "mode": "external", "discover_authorities": False,
        "query_servers": ["192.0.2.53"], **extra,
    }]})[0]


def seed(tmp_path):
    root = core.private_dir(tmp_path / "state")
    imports = core.private_dir(root / "imports")
    export = imports / "trusted.zone"
    export.write_text(BASE)
    export.chmod(0o600)
    # A historical desired reference must not depend on ongoing provider exports.
    os.utime(export, (time.time() - 86400 * 400, time.time() - 86400 * 400))
    candidate = core.stage_baseline(root, "monitor", ZONE, "trusted")
    core.approve(root, "monitor", ZONE, candidate["hash"], 300)
    export.unlink()
    return root


def stored(root):
    with core.locked_state(root, "monitor", ZONE) as (_, state):
        return copy.deepcopy(state)


def fake_probe(records, servers, *, changed=None, complete=True, failed=False):
    groups = {}
    for row in records:
        groups.setdefault((row[0], row[1]), []).append(row)
    observations = []
    for server in servers:
        for (owner, kind), before in sorted(groups.items()):
            after = copy.deepcopy(before)
            if changed and (owner, kind) == changed[0]:
                after = copy.deepcopy(changed[1])
            observations.append({
                "server": server, "owner": owner, "type": kind, "before": before,
                "after": [] if failed else after,
                "outcome": "error" if failed else ("match" if before == after else "changed"),
                **({"error": "connection failed"} if failed else {}),
            })
    expected = len(observations)
    return {
        "checked": 0 if failed else expected,
        "expected": expected,
        "complete": complete and not failed,
        "observations": observations,
        "failures": expected if failed else 0,
        "excluded": [], "excluded_count": 0,
        "server_results": {server: {
            "checked": 0 if failed else len(groups), "failed": len(groups) if failed else 0,
        } for server in servers},
    }


def install_network(monkeypatch, *, changed=None, failed=False, census=None, delegation=None):
    calls = []
    def probe(zone, records, servers, **kwargs):
        calls.append(("probe", servers, kwargs["deadline"] - time.monotonic()))
        return fake_probe(records, servers, changed=changed, failed=failed)
    def collect(*args, **kwargs):
        calls.append(("census", args[0]))
        if census is None:
            raise dns.exception.DNSException("AXFR refused")
        return census
    monkeypatch.setattr(external, "probe_baseline", probe)
    monkeypatch.setattr(core, "collect", collect)
    if delegation is not None:
        monkeypatch.setattr(external, "discover_delegation", lambda *args, **kwargs: copy.deepcopy(delegation))
    return calls


def delegation(address="192.0.2.53", *, complete=True, ds=None):
    return {"ok": True, "complete": complete, "observed_at": int(time.time()),
            "ns": ["ns.example.test."], "ds": ds or [],
            "glue": {"ns.example.test.": [address]},
            "addresses": {"ns.example.test.": [address]}, "details": []}


def test_trusted_historical_reference_survives_provider_export_disappearance(tmp_path, monkeypatch):
    root = seed(tmp_path)
    before = stored(root)["approved"]
    calls = install_network(monkeypatch)
    result = core.poll(root, "monitor", config())
    assert result["ok"] and result["mode"] == "external"
    assert result["collection"]["state"] == 1
    assert result["integrity"]["state"] == result["resolution"]["state"] == 0
    assert result["coverage"]["state"] == 1
    assert not result["coverage"]["full_zone"]
    assert result["coverage"]["checked"] == result["coverage"]["expected"] > 0
    assert result["inventory_source"] == "approved_baseline"
    assert stored(root)["approved"] == before
    assert calls[0][0] == "probe" and calls[1][0] == "census"


def test_api_and_axfr_outage_cannot_hide_mail_takeover(tmp_path, monkeypatch):
    root = seed(tmp_path)
    original = stored(root)["approved"]
    changed = snap(BASE.replace("10 mail.example.test.", "10 attacker.example.test."))
    mx = [r for r in changed["records"] if r[1] == "MX"]
    install_network(monkeypatch, changed=((ZONE, "MX"), mx))
    result = core.poll(root, "monitor", config())
    assert result["collection"]["state"] == 1
    for name in ("integrity", "changes", "resolution"):
        assert result[name]["state"] == 2
    assert stored(root)["approved"] == original
    assert any("attacker.example.test." in line for line in result["changes"]["details"])


def test_lost_query_keeps_earlier_critical_evidence_and_success_clears_it(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, changed=(("www.example.test.", "A"), []))
    assert core.poll(root, "monitor", config())["integrity"]["state"] == 2
    install_network(monkeypatch, failed=True)
    incomplete = core.poll(root, "monitor", config())
    assert incomplete["integrity"]["state"] == 2
    assert incomplete["coverage"]["state"] == 3
    assert incomplete["availability"]["state"] == 2
    install_network(monkeypatch)
    assert core.poll(root, "monitor", config())["integrity"]["state"] == 0
    assert not stored(root)["probe_findings"]


def test_cname_takeover_does_not_inherit_muted_a_policy(tmp_path, monkeypatch):
    root = seed(tmp_path)
    changed = snap(BASE.replace("www IN A 192.0.2.80", "www IN CNAME attacker.example.test."))
    alias = [r for r in changed["records"] if r[0] == "www.example.test."]
    install_network(monkeypatch, changed=(("www.example.test.", "A"), alias))
    result = core.poll(root, "monitor", config(muted_types=["A"]))
    assert result["resolution"]["state"] == 2
    assert result["integrity"]["state"] == 2


def test_serial_progression_policy_applies_to_direct_answers(tmp_path, monkeypatch):
    root = seed(tmp_path)
    changed = snap(BASE.replace("1 3600", "2 3600"))
    soa = [r for r in changed["records"] if r[1] == "SOA"]
    install_network(monkeypatch, changed=((ZONE, "SOA"), soa))
    assert core.poll(root, "monitor", config())["integrity"]["state"] == 0
    assert core.poll(root, "monitor", config(protected=[ZONE]))["integrity"]["state"] == 2


def test_missing_baseline_never_becomes_approved_from_direct_dns(tmp_path, monkeypatch):
    root = core.private_dir(tmp_path / "state")
    calls = install_network(monkeypatch, census=snap())
    result = core.poll(root, "monitor", config())
    assert result["baseline"]["state"] == 3
    assert result["integrity"]["state"] == 3
    assert stored(root)["approved"] is None
    assert not any(call[0] == "probe" for call in calls)


def test_extra_unknown_name_only_detected_when_full_transfer_available(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, census=snap(BASE + "new IN TXT \"unapproved\"\n"))
    result = core.poll(root, "monitor", config())
    assert result["coverage"]["full_zone"]
    assert result["coverage"]["state"] == 0
    assert result["integrity"]["state"] == 2
    assert result["resolution"]["state"] == 0
    install_network(monkeypatch)
    outage = core.poll(root, "monitor", config())
    assert outage["integrity"]["state"] == 2
    assert not outage["coverage"]["full_zone"]


def test_direct_matching_rrset_can_clear_old_same_server_axfr_difference(tmp_path, monkeypatch):
    root = seed(tmp_path)
    changed = snap(BASE.replace("192.0.2.80", "192.0.2.81"))
    install_network(monkeypatch, census=changed)
    assert core.poll(root, "monitor", config())["integrity"]["state"] == 2
    install_network(monkeypatch)
    assert core.poll(root, "monitor", config())["integrity"]["state"] == 0


def test_local_zone_file_cannot_claim_current_public_census(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, census=snap())
    result = core.poll(root, "monitor", config(sources=["file:known"]))
    assert result["collection"]["state"] == 0
    assert not result["coverage"]["full_zone"]


def test_delegation_uses_old_and_new_targets_and_requires_separate_approval(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, delegation=delegation())
    first = core.poll(root, "monitor", config(discover_authorities=True))
    assert first["delegation"]["state"] == 1
    candidate = stored(root)["delegation_candidate"]
    core.approve_delegation(root, "monitor", ZONE, candidate["hash"], 300)
    calls = install_network(monkeypatch, delegation=delegation("192.0.2.54"))
    changed = core.poll(root, "monitor", config(discover_authorities=True))
    assert changed["delegation"]["state"] == 2
    assert calls[0][0] == "probe" and set(calls[0][1]) == {"192.0.2.53", "192.0.2.54"}
    assert stored(root)["approved_delegation"]["hash"] == candidate["hash"]


def test_failed_ds_query_is_not_a_ds_deletion_or_fresh_candidate(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, delegation=delegation(ds=["12345 13 2 " + "AB" * 32]))
    core.poll(root, "monitor", config(discover_authorities=True))
    candidate = stored(root)["delegation_candidate"]
    core.approve_delegation(root, "monitor", ZONE, candidate["hash"], 300)
    install_network(monkeypatch, delegation=delegation(complete=False))
    result = core.poll(root, "monitor", config(discover_authorities=True))
    assert result["delegation"]["state"] == 3
    assert result["resolution"]["state"] == 0
    with pytest.raises(ValueError):
        core.approve_delegation(root, "monitor", ZONE, candidate["hash"], 300)


def test_corrupt_delegation_hash_fails_closed_before_queries(tmp_path, monkeypatch):
    root = seed(tmp_path)
    with core.locked_state(root, "monitor", ZONE) as (path, state):
        data = external.canonical_delegation(delegation())
        state["approved_delegation"] = {"data": data, "hash": "0" * 64}
        core.write_state(path, state)
    calls = install_network(monkeypatch)
    result = core.poll(root, "monitor", config())
    assert not result["ok"]
    assert not calls


def test_child_delegation_does_not_become_a_parent_monitoring_target():
    current = snap(BASE + "child IN NS ns.child.example.test.\nns.child IN A 192.0.2.99\n")
    assert external.reference_targets(ZONE, current["records"]) == ["192.0.2.53"]


def test_failed_state_write_preserves_current_critical_answer(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, changed=(("www.example.test.", "A"), []))
    def fail_write(*args):
        raise OSError("disk full")
    monkeypatch.setattr(core, "write_state", fail_write)
    result = core.poll(root, "monitor", config())
    assert result["ok"]
    assert result["collection"]["state"] == 2
    assert result["integrity"]["state"] == 2


def test_pending_evidence_cap_cannot_mask_observed_critical(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, changed=(("www.example.test.", "A"), []))
    monkeypatch.setattr(external, "MAX_EVIDENCE_BYTES", 1)
    result = core.poll(root, "monitor", config())
    assert result["ok"] and result["integrity"]["state"] == 2
    install_network(monkeypatch, failed=True)
    result = core.poll(root, "monitor", config())
    assert result["integrity"]["state"] == 2


def test_census_detail_cap_retains_critical_severity(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, census=snap(BASE + "new IN A 192.0.2.99\n"))
    monkeypatch.setattr(external, "MAX_EVIDENCE_BYTES", 1)
    result = core.poll(root, "monitor", config())
    assert result["ok"] and result["integrity"]["state"] == 2
    assert any("detail limits" in item for item in result["changes"]["details"])


def test_ui_values_validate_and_zero_external_queries_rejected():
    assert config(change_state="critical")["change_state"] == 2
    assert config(change_state="warning")["change_state"] == 1
    with pytest.raises(ValueError):
        config(resolution_limit=0)



def test_proven_ns_takeover_is_critical_even_if_ds_queries_fail(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, delegation=delegation())
    core.poll(root, "monitor", config(discover_authorities=True))
    candidate = stored(root)["delegation_candidate"]
    core.approve_delegation(root, "monitor", ZONE, candidate["hash"], 300)
    partial = delegation("192.0.2.54", complete=False)
    partial.update(ns_complete=True, ds_complete=False)
    install_network(monkeypatch, delegation=partial)
    result = core.poll(root, "monitor", config(discover_authorities=True))
    assert result["delegation"]["state"] == 2
    install_network(monkeypatch, delegation={"ok": False, "complete": False, "addresses": {}})
    result = core.poll(root, "monitor", config(discover_authorities=True))
    assert result["delegation"]["state"] == 2


def test_output_inventory_limit_cannot_hide_critical_dns(tmp_path, monkeypatch):
    root = seed(tmp_path)
    install_network(monkeypatch, changed=(("www.example.test.", "A"), []))
    result = core.poll(root, "monitor", config())
    limited = json.loads(core.emission(result, 10))
    assert limited["ok"] and limited["inventory_source"] == "none"
    assert limited["integrity"]["state"] == 2
    assert limited["resolution"]["state"] == 2


def test_census_source_churn_keeps_a_bounded_critical_marker(monkeypatch):
    state = {"history": [], "snapshot_findings": {}, "probe_findings": {}}
    expected = snap()
    actual = snap(BASE + "new IN TXT \"unapproved\"\n")
    monkeypatch.setattr(external, "MAX_CENSUS_SOURCES", 1)
    external.census_changes(state, {"axfr:192.0.2.53": actual}, expected, config(), 1)
    external.census_changes(state, {"axfr:192.0.2.54": actual}, expected, config(), 2)
    assert len(state["snapshot_findings"]) == 1
    assert state["census_overflow"]["state"] == 2
    result = external.aggregate_changes(state, config(), {"state": 0, "details": []}, expected)
    assert result["state"] == 2


def install_census_network(monkeypatch, snapshots):
    """Provide independently mutable complete snapshots and authoritative probes."""
    install_network(monkeypatch)

    def collect(source, *args, **kwargs):
        if source not in snapshots:
            raise dns.exception.DNSException("AXFR refused")
        return snapshots[source]

    monkeypatch.setattr(core, "collect", collect)


@pytest.mark.parametrize(("updated", "integrity_level"), [
    (BASE.replace("1 3600", "2 3600"), 0),
    (BASE + 'new IN TXT "unapproved"\n', 2),
])
def test_complete_census_replication_obeys_grace_and_recovers(tmp_path, monkeypatch, updated, integrity_level):
    root = seed(tmp_path)
    clock = [1000]
    monkeypatch.setattr(external.time, "time", lambda: clock[0])
    snapshots = {"axfr:192.0.2.53": snap(), "axfr:192.0.2.54": snap(updated)}
    install_census_network(monkeypatch, snapshots)
    settings = config(query_servers=["192.0.2.53", "192.0.2.54"], replication_grace=30)

    first = core.poll(root, "monitor", settings)
    assert first["coverage"]["full_zone"]
    assert first["replication"]["state"] == 1
    assert first["integrity"]["state"] == integrity_level
    assert stored(root)["census_mismatch_since"] == 1000
    assert any("axfr:192.0.2.54" in detail for detail in first["replication"]["details"])

    clock[0] = 1029
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 1
    clock[0] = 1030
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 2

    clock[0] = 1031
    snapshots["axfr:192.0.2.54"] = snap()
    recovered = core.poll(root, "monitor", settings)
    assert recovered["replication"]["state"] == 0
    assert recovered["integrity"]["state"] == 0
    assert "census_mismatch_since" not in stored(root)

    clock[0] = 1032
    snapshots["axfr:192.0.2.54"] = snap(updated)
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 1
    assert stored(root)["census_mismatch_since"] == 1032


def test_partial_census_requires_proof_to_start_and_full_agreement_to_reset_grace(tmp_path, monkeypatch):
    root = seed(tmp_path)
    clock = [1000]
    monkeypatch.setattr(external.time, "time", lambda: clock[0])
    snapshots = {"axfr:192.0.2.53": snap()}
    install_census_network(monkeypatch, snapshots)
    settings = config(query_servers=["192.0.2.53", "192.0.2.54", "192.0.2.55"], replication_grace=30)
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 0
    assert "census_mismatch_since" not in stored(root)

    clock[0] = 1020
    snapshots["axfr:192.0.2.54"] = snap(BASE.replace("1 3600", "2 3600"))
    partial = core.poll(root, "monitor", settings)
    assert not partial["coverage"]["full_zone"]
    assert partial["replication"]["state"] == 1
    assert stored(root)["census_mismatch_since"] == 1020

    # Agreement of the two responders cannot resolve the missing third server.
    clock[0] = 1050
    snapshots["axfr:192.0.2.54"] = snap()
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 3
    assert stored(root)["census_mismatch_since"] == 1020

    clock[0] = 1051
    snapshots["axfr:192.0.2.54"] = snap(BASE.replace("1 3600", "2 3600"))
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 2
    clock[0] = 1052
    snapshots.clear()
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 3
    assert stored(root)["census_mismatch_since"] == 1020

    clock[0] = 1053
    snapshots.update({f"axfr:192.0.2.{suffix}": snap() for suffix in (53, 54, 55)})
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 0
    assert "census_mismatch_since" not in stored(root)


def test_new_census_grace_cannot_downgrade_expired_direct_replication(tmp_path, monkeypatch):
    root = seed(tmp_path)
    clock = [1000]
    monkeypatch.setattr(external.time, "time", lambda: clock[0])
    snapshots = {}
    install_census_network(monkeypatch, snapshots)
    changed = snap(BASE.replace("192.0.2.80", "192.0.2.81"))
    changed_a = [row for row in changed["records"] if row[0] == "www.example.test."]

    def probe(zone, records, servers, **kwargs):
        result = fake_probe(records, servers)
        for observation in result["observations"]:
            if observation["server"] == "192.0.2.54" and observation["owner"] == "www.example.test.":
                observation["after"] = changed_a
                observation["outcome"] = "changed"
        return result

    monkeypatch.setattr(external, "probe_baseline", probe)
    settings = config(query_servers=["192.0.2.53", "192.0.2.54"], replication_grace=30)
    assert core.poll(root, "monitor", settings)["replication"]["state"] == 1

    clock[0] = 1030
    snapshots.update({"axfr:192.0.2.53": snap(), "axfr:192.0.2.54": snap(BASE.replace("1 3600", "2 3600"))})
    result = core.poll(root, "monitor", settings)
    assert result["replication"]["state"] == 2
    assert result["integrity"]["state"] == 2
    assert stored(root)["query_mismatch_since"] == 1000
    assert stored(root)["census_mismatch_since"] == 1030


def test_census_grace_keeps_partial_query_unknown_and_differing_sources(tmp_path, monkeypatch):
    root = seed(tmp_path)
    snapshots = {"axfr:192.0.2.53": snap(), "axfr:192.0.2.54": snap(BASE.replace("1 3600", "2 3600"))}
    install_census_network(monkeypatch, snapshots)
    monkeypatch.setattr(external, "probe_baseline", lambda zone, records, servers, **kwargs:
                        fake_probe(records, servers, failed=True))
    result = core.poll(root, "monitor", config(query_servers=["192.0.2.53", "192.0.2.54"]))
    assert result["replication"]["state"] == 3
    assert "snapshots disagree" in result["replication"]["summary"]
    assert any("axfr:192.0.2.53" in detail for detail in result["replication"]["details"])
    assert any("axfr:192.0.2.54" in detail for detail in result["replication"]["details"])


def test_file_snapshot_cannot_create_public_replication_disagreement(tmp_path, monkeypatch):
    root = seed(tmp_path)
    snapshots = {
        "axfr:192.0.2.53": snap(), "axfr:192.0.2.54": snap(),
        "file:historical": snap(BASE.replace("1 3600", "2 3600")),
    }
    install_census_network(monkeypatch, snapshots)
    result = core.poll(root, "monitor", config(query_servers=["192.0.2.53", "192.0.2.54"],
                                             sources=list(snapshots)))
    assert result["coverage"]["full_zone"]
    assert result["collection"]["state"] == 1
    assert result["replication"]["state"] == 0
    assert "census_mismatch_since" not in stored(root)


@pytest.mark.parametrize("follow_up", ["partial", "failed"])
def test_delegation_approval_resolves_old_alarm_without_muting_new_changes(tmp_path, monkeypatch, follow_up):
    root = seed(tmp_path)
    settings = config(discover_authorities=True)
    install_network(monkeypatch, delegation=delegation())
    core.poll(root, "monitor", settings)
    initial = stored(root)["delegation_candidate"]
    core.approve_delegation(root, "monitor", ZONE, initial["hash"], 300)

    install_network(monkeypatch, delegation=delegation("192.0.2.54"))
    assert core.poll(root, "monitor", settings)["delegation"]["state"] == 2
    changed = stored(root)
    candidate = changed["delegation_candidate"]
    assert changed["delegation_pending"]["state"] == 2
    with pytest.raises(ValueError):
        core.approve_delegation(root, "monitor", ZONE, initial["hash"], 300)
    assert stored(root)["delegation_pending"] == changed["delegation_pending"]

    core.approve_delegation(root, "monitor", ZONE, candidate["hash"], 300)
    approved = stored(root)
    assert approved["approved_delegation"]["hash"] == candidate["hash"]
    assert "delegation_pending" not in approved
    assert approved["approved"] == changed["approved"]
    assert approved["history"][-1]["event"] == "delegation-approval"

    failed = {"ok": False, "complete": False, "addresses": {}}
    partial = delegation("192.0.2.54", complete=False)
    partial.update(ns_complete=True, ds_complete=False)
    install_network(monkeypatch, delegation=partial if follow_up == "partial" else failed)
    assert core.poll(root, "monitor", settings)["delegation"]["state"] == 3
    assert "delegation_pending" not in stored(root)

    # A subsequent positively observed change still latches across an outage.
    new_change = delegation("192.0.2.55", complete=False)
    new_change.update(ns_complete=True, ds_complete=False)
    install_network(monkeypatch, delegation=new_change)
    assert core.poll(root, "monitor", settings)["delegation"]["state"] == 2
    assert stored(root)["approved_delegation"]["hash"] == candidate["hash"]
    install_network(monkeypatch, delegation=failed)
    assert core.poll(root, "monitor", settings)["delegation"]["state"] == 2


@pytest.mark.parametrize("transfer,expected", [("required", 2), ("legacy", 1), ("optional", 0), ("disabled", 0)])
def test_transfer_refusal_keeps_content_alerts(tmp_path, monkeypatch, transfer, expected):
    root = seed(tmp_path)
    install_network(monkeypatch, changed=(("www.example.test.", "A"), []))
    calls = []

    def refuse(source, *args):
        calls.append(source)
        raise dns.query.TransferError(dns.rcode.REFUSED)

    monkeypatch.setattr(core, "collect", refuse)
    result = core.poll(root, "monitor", config(transfer_policy=transfer))
    assert result["collection"]["state"] == expected
    assert result["integrity"]["state"] == 2
    assert result["coverage"]["state"] == 1
    assert calls == ([] if transfer == "disabled" else ["axfr:192.0.2.53"])


@pytest.mark.parametrize("transfer", ["optional", "disabled"])
def test_failed_explicit_export_is_never_optional(tmp_path, monkeypatch, transfer):
    root = seed(tmp_path)
    calls = install_network(monkeypatch)
    result = core.poll(root, "monitor", config(transfer_policy=transfer, sources=["file:missing"]))
    assert ("census", "file:missing") in calls
    assert result["collection"]["state"] == 1


def test_ipv4_policy_retains_ipv6_delegation_and_detects_v6_only_ns(tmp_path, monkeypatch):
    root = seed(tmp_path)
    observed = delegation()
    addresses = observed["addresses"]["ns.example.test."]
    addresses.append("2001:db8::53")
    calls = install_network(monkeypatch, delegation=observed, census=snap())
    rule = config(discover_authorities=True, transport_policy="ipv4", transfer_policy="required")
    first = core.poll(root, "monitor", rule)
    assert first["collection"]["state"] == 0
    assert first["availability"]["state"] == 0
    assert first["coverage"]["state"] == 1
    assert calls[0][1] == ["192.0.2.53"] and len(calls) == 2
    core.approve_delegation(root, "monitor", ZONE, first["delegation_candidate"]["hash"], 300)
    addresses[1] = "2001:db8::55"
    assert core.poll(root, "monitor", rule)["delegation"]["state"] == 2
    addresses.pop(0)
    missing = core.poll(root, "monitor", rule)
    assert missing["availability"]["state"] == missing["coverage"]["state"] == 3
    assert missing["policy"]["missing_ns"] == 1


def test_reject_incompatible_policies():
    for kwargs in ({"transport_policy": "auto"}, {"transfer_policy": "never"},
                   {"mode": "zone", "sources": ["axfr:192.0.2.53"], "transfer_policy": "disabled"},
                   {"transfer_policy": "required", "sources": ["file:only"]}):
        with pytest.raises(ValueError):
            config(**kwargs)


def test_restricted_transport_can_recover_only_observed_disagreements():
    state = {}
    a, b, v6 = "192.0.2.53", "192.0.2.54", "2001:db8::53"
    records = snap()["records"]
    rule = config(transport_policy="ipv4")
    for endpoints in ([a, b], [a, b, v6]):
        divergent = fake_probe(records, endpoints)
        divergent["observations"][-1]["after"] = []
        assert external.probe_replication(state, divergent, rule, 1)["state"] == 1
        restored = dict(fake_probe(records, [a, b]), restricted=True)
        assert external.probe_replication(state, restored, rule, 2)["state"] == (3 if v6 in endpoints else 0)
        assert external.probe_replication(state, fake_probe(records, endpoints), rule, 3)["state"] == 0
        assert not state


def test_restricted_transport_census_can_recover_without_claiming_full_coverage(tmp_path, monkeypatch):
    root = seed(tmp_path)
    rule = config(transport_policy="ipv4", query_servers=["192.0.2.53", "192.0.2.54", "2001:db8::53"])
    snapshots = {"axfr:192.0.2.53": snap(), "axfr:192.0.2.54": snap(BASE.replace("192.0.2.80", "192.0.2.81"))}
    install_census_network(monkeypatch, snapshots)
    assert core.poll(root, "monitor", rule)["replication"]["state"] == 1
    snapshots["axfr:192.0.2.54"] = snap()
    recovery = core.poll(root, "monitor", rule)
    assert recovery["replication"]["state"] == recovery["integrity"]["state"] == 0
    assert recovery["coverage"]["state"] == 1 and not recovery["coverage"]["full_zone"]
