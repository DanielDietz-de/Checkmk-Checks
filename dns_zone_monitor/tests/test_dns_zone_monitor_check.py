"""Verify independent DNS states, honest coverage and bounded untrusted payloads."""

import copy
import importlib.util
import json
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace
from enum import IntEnum

import pytest


class FakeState(IntEnum):
    OK = 0
    WARN = 1
    CRIT = 2
    UNKNOWN = 3


@pytest.fixture
def check(monkeypatch):
    api = ModuleType("cmk.agent_based.v2")
    for name in ("AgentSection", "CheckPlugin", "InventoryPlugin", "Metric", "Result", "Service", "TableRow"):
        setattr(api, name, lambda *args, **kwargs: SimpleNamespace(args=args, **kwargs))
    api.State = FakeState
    monkeypatch.setitem(sys.modules, "cmk.agent_based.v2", api)
    path = Path(__file__).parents[1] / "src/dns_zone_monitor/agent_based/dns_zone_monitor.py"
    spec = importlib.util.spec_from_file_location("dns_zone_monitor_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def payload():
    now = time.time()
    value = {
        "zone": "example.test.",
        "mode": "external",
        "ok": True,
        "observed_at": now,
        "records": [["www.example.test.", "A", 300, "c0000201", "192.0.2.1"]],
        "hash": "a" * 64,
        "inventory_source": "approved_baseline",
        "inventory_observed_at": now - 86400,
    }
    for kind in ("collection", "integrity", "changes", "replication", "resolution", "availability",
                 "delegation", "coverage", "baseline"):
        value[kind] = {"state": 0, "summary": "Verified", "details": []}
    value["changes"]["count"] = 0
    value["resolution"]["checked"] = 2
    value["coverage"].update(checked=2, expected=2, full_zone=True)
    return value


def section(check, data):
    return check.parse_dns_zone_monitor([[json.dumps(data)]])


def first_result(check, kind, data):
    return next(check.check_dns_zone_monitor(f"example.test. {kind}", section(check, data)))


def test_discovery_even_on_initial_failure(check):
    data = {"zone": "example.test.", "mode": "external", "ok": False, "error": "failed"}
    parsed = section(check, data)
    assert len(list(check.discover_dns_zone_monitor(parsed))) == 9
    assert first_result(check, "Collection", data).state == FakeState.CRIT
    assert first_result(check, "Changes", data).state == FakeState.UNKNOWN


def test_axfr_outage_cannot_hide_critical_direct_mismatch(check):
    data = payload()
    data["collection"] = {"state": 1, "summary": "AXFR refused"}
    data["integrity"] = {"state": 2, "summary": "MX target changed"}
    data["changes"] = {"state": 2, "summary": "One observed change", "count": 1}
    data["resolution"] = {"state": 2, "summary": "Authoritative answer differs", "checked": 2}
    assert first_result(check, "Collection", data).state == FakeState.WARN
    for kind in ("Integrity", "Changes", "Resolution"):
        assert first_result(check, kind, data).state == FakeState.CRIT
    assert first_result(check, "Availability", data).state == FakeState.OK


def test_no_baseline_never_appears_as_zero_change_success(check):
    data = payload()
    data.update(records=[], hash=None, inventory_source="none", inventory_observed_at=None)
    data["baseline"] = {"state": 1, "summary": "Reference must be approved"}
    data["changes"].update(state=3, summary="No trusted reference")
    data["integrity"].update(state=3, summary="No trusted reference")
    data["coverage"].update(state=3, summary="No known RRsets", checked=0, expected=0, full_zone=False)
    assert first_result(check, "Baseline", data).state == FakeState.WARN
    assert first_result(check, "Changes", data).state == FakeState.UNKNOWN
    assert list(check.inventory_dns_zone_monitor(section(check, data))) == []


def test_partial_coverage_cannot_claim_ok_and_does_not_mask_mismatches(check):
    data = payload()
    data["coverage"].update(checked=1, expected=2, full_zone=False)
    assert first_result(check, "Coverage", data).state == FakeState.UNKNOWN
    data["coverage"]["state"] = 2
    assert first_result(check, "Coverage", data).state == FakeState.CRIT
    data["coverage"].update(state=0, checked=2)
    result = first_result(check, "Coverage", data)
    assert result.state == FakeState.WARN
    assert "unknown DNS names" in result.summary


def test_stale_data_never_ok_or_inventoried(check):
    data = payload()
    data["observed_at"] = time.time() - 301
    assert first_result(check, "Integrity", data).state == FakeState.UNKNOWN
    assert first_result(check, "Collection", data).state == FakeState.CRIT
    assert list(check.inventory_dns_zone_monitor(section(check, data))) == []


def test_inventory_keeps_reference_provenance_and_original_timestamp(check):
    data = payload()
    entry = next(check.inventory_dns_zone_monitor(section(check, data)))
    assert entry.key_columns["owner"] == "www.example.test."
    assert entry.inventory_columns["ttl"] == 300
    assert entry.inventory_columns["source"] == "approved_baseline"
    assert entry.inventory_columns["reference_timestamp"] == int(data["inventory_observed_at"])
    data["inventory_source"] = "live_snapshot"
    assert list(check.inventory_dns_zone_monitor(section(check, data))) == []
    data["inventory_observed_at"] = time.time()
    assert next(check.inventory_dns_zone_monitor(section(check, data))).inventory_columns["source"] == "live_snapshot"


def test_legacy_payload_keeps_original_service_names(check):
    data = payload()
    for key in ("mode", "collection", "integrity", "availability", "delegation", "coverage", "baseline",
                "inventory_source", "inventory_observed_at"):
        del data[key]
    parsed = section(check, data)
    assert [service.item for service in check.discover_dns_zone_monitor(parsed)] == [
        "example.test. Collection", "example.test. Integrity", "example.test. Changes",
        "example.test. Replication", "example.test. Resolution",
    ]
    assert first_result(check, "Collection", data).state == FakeState.OK
    entry = next(check.inventory_dns_zone_monitor(parsed))
    assert entry.inventory_columns["source"] == "live_snapshot"


def test_duplicate_payload_and_json_keys_rejected(check):
    row = [json.dumps({"zone": "example.test.", "ok": False})]
    with pytest.raises(ValueError, match="Duplicate DNS zone"):
        check.parse_dns_zone_monitor([row, row])
    with pytest.raises(ValueError, match="Duplicate JSON"):
        check.parse_dns_zone_monitor([['{"zone":"example.test.","ok":true,"ok":false}']])


@pytest.mark.parametrize("mutate", [
    lambda data: data.pop("integrity"),
    lambda data: data["coverage"].update(checked=3, expected=2),
    lambda data: data["resolution"].update(checked=True),
    lambda data: data["changes"].update(count=-1),
    lambda data: data["baseline"].update(state="0"),
    lambda data: data.update(zone="example.test.\n<<<local>>>"),
    lambda data: data.update(inventory_source="provider_api"),
    lambda data: data["records"][0].__setitem__(2, -1),
    lambda data: data["records"][0].__setitem__(3, "not-hex"),
    lambda data: data.update(observed_at=float("nan")),
    lambda data: data.update(observed_at=10**1000),
    lambda data: data.update(zone="example.\u2028test."),
    lambda data: data.update(ok=1),
])
def test_malformed_and_adversarial_payloads_rejected(check, mutate):
    data = copy.deepcopy(payload())
    mutate(data)
    with pytest.raises(ValueError):
        section(check, data)


def test_control_characters_cannot_inject_check_output(check):
    data = payload()
    data["changes"].update(state=2, count=1, summary="TXT changed\n0 other-service | fake=0",
                           details=["value\r\nnext\x00|metric=1"])
    results = list(check.check_dns_zone_monitor("example.test. Changes", section(check, data)))
    for result in results:
        for field in ("summary", "notice"):
            if hasattr(result, field):
                text = getattr(result, field)
                assert "\n" not in text and "\r" not in text and "\x00" not in text and "|" not in text


def test_whole_section_bound_and_malformed_items(check, monkeypatch):
    monkeypatch.setattr(check, "MAX_SECTION", 10)
    with pytest.raises(ValueError, match="size bound"):
        section(check, payload())
    assert next(check.check_dns_zone_monitor("invalid-item", {})).state == FakeState.UNKNOWN
    assert next(check.check_dns_zone_monitor("example.test. Unknown", {})).state == FakeState.UNKNOWN


def test_pending_candidate_and_delegation_inventory_are_separate(check):
    data = payload()
    data["candidate"] = {"hash": "b" * 64, "ui_token": "c" * 64,
                         "records": [["mail.example.test.", "A", 600, "c0000202", "192.0.2.2"]],
                         "completeness": "partial", "provenance": "authoritative-discovery",
                         "staged_at": time.time()}
    data["delegation_candidate"] = {"hash": "d" * 64, "ui_token": "e" * 64, "observed_at": time.time(),
        "data": {"ns": ["ns.example.test."], "ds": [], "glue": {}, "addresses": {"ns.example.test.": ["192.0.2.53"]}}}
    rows = list(check.inventory_dns_zone_monitor(section(check, data)))
    candidates = [r for r in rows if r.path == ["networking", "dns_zone_candidates"]]
    assert len(candidates) == 1
    assert candidates[0].inventory_columns["scope"] == "partial"
    assert candidates[0].inventory_columns["approval_code"] == "c" * 64
    delegation = [r for r in rows if r.path == ["networking", "dns_delegation_candidates"]]
    assert {r.key_columns["field"] for r in delegation} == {"ns", "ds", "glue", "addresses"}
    assert all(r.inventory_columns["approval_code"] == "e" * 64 for r in delegation)
    reference = [r for r in rows if r.path == ["networking", "dns_zone_records"]]
    assert len(reference) == 1 and reference[0].key_columns["owner"] == "www.example.test."
    differences = [r for r in rows if r.path == ["networking", "dns_zone_candidate_changes"]]
    assert {r.inventory_columns["change"] for r in differences} == {"newly observed", "removed from candidate"}
    data["candidate"]["ui_token"] = "bad"
    with pytest.raises(ValueError):
        section(check, data)


def test_partial_approved_inventory_has_distinct_provenance(check):
    data = payload()
    data["inventory_source"] = "approved_partial_baseline"
    entry = next(check.inventory_dns_zone_monitor(section(check, data)))
    assert entry.inventory_columns["source"] == "approved_partial_baseline"


def test_combined_large_reference_and_candidate_compacted_before_parser(check):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parents[1] / "src/dns_zone_monitor/libexec"))
    import dns_zone_core as core
    data = payload()
    # Both inventories are individually below the 16 MiB snapshot cap,
    # but their combined JSON would exceed the parser's 20 MiB line cap.
    rows = [[f"r{i}.example.test.", "TXT", 300, "ab" * 30000, "x" * 60000]
            for i in range(100)]
    data["records"] = rows
    data["candidate"] = {"hash": "b" * 64, "ui_token": "c" * 64,
                         "records": rows, "completeness": "complete",
                         "provenance": "complete-census:test", "staged_at": time.time()}
    data["baseline"]["details"] = ["Setup approval code: " + "c" * 64]
    data["integrity"].update(state=2, summary="Proven DNS manipulation")
    assert len(core.encoded(rows)) < core.MAX_INPUT
    assert check.MAX_LINE < len(core.encoded(data)) < check.MAX_SECTION
    emitted = core.emission(data, check.MAX_SECTION)
    assert len(emitted) <= check.MAX_LINE
    parsed = check.parse_dns_zone_monitor([[emitted.decode()]])
    result = next(check.check_dns_zone_monitor("example.test. Integrity", parsed))
    assert result.state == FakeState.CRIT
    assert parsed["example.test."]["inventory_source"] == "none"
    assert parsed["example.test."].get("candidate") is None
    assert not any("Setup approval code:" in line for line in parsed["example.test."]["baseline"]["details"])


def test_policy_inventory_and_metrics(check):
    data = payload()
    data["policy"] = dict(transport="ipv4", transfer="disabled", selected=3, excluded=3,
                          redundant_outages=0, missing_ns=0)
    parsed = section(check, data)
    row = next(check.inventory_dns_zone_monitor(parsed))
    assert row.inventory_columns == data["policy"]
    results = list(check.check_dns_zone_monitor("example.test. Availability", parsed))
    assert ("dns_zone_excluded", 3) in [result.args for result in results]
    data["policy"]["excluded"] = -1
    with pytest.raises(ValueError):
        section(check, data)
