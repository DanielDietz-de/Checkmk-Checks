"""Exercise certificate metadata trust boundaries and central security decisions.

Fixtures contain synthetic metadata only. Public Checkmk API doubles are scoped
to each test with monkeypatch; these tests do not claim clean-site validation.
"""

import copy
from datetime import datetime, timezone
from enum import IntEnum
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest


NOW = datetime(2026, 1, 15, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400
FILE_HASH = "a" * 64
KEY_HASH = "b" * 64
CERT_HASH = "c" * 64


class FakeState(IntEnum):
    """Provide only the four public state values needed by the checks."""

    OK = 0
    WARN = 1
    CRIT = 2
    UNKNOWN = 3


@pytest.fixture
def check(monkeypatch):
    """Load one isolated module with reversible Checkmk API doubles and clock."""
    for name in ("cmk", "cmk.agent_based", "cmk.agent_based.v2"):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    api = sys.modules["cmk.agent_based.v2"]
    for name in ("AgentSection", "CheckPlugin", "Metric", "Result", "Service"):
        setattr(api, name, lambda *args, _api_name=name, **kwargs: SimpleNamespace(
            api_type=_api_name, args=args, **kwargs))
    api.State = FakeState
    path = Path(__file__).parents[1] / "src/certificate_hygiene/agent_based/certificate_hygiene.py"
    spec = importlib.util.spec_from_file_location("certificate_hygiene_check_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: NOW))
    return module


def certificate(**changes):
    """Return public metadata for an ordinary strong, currently valid leaf."""
    result = {
        "fingerprint": CERT_HASH,
        "key_fingerprint": KEY_HASH,
        "not_before": NOW - DAY,
        "not_after": NOW + 90 * DAY,
        "key_type": "RSA",
        "key_bits": 3072,
        "signature_hash": "sha256",
        "is_ca": False,
    }
    result.update(changes)
    return result


def candidate(kind="private_key", **changes):
    """Model supported facts without including certificate or private-key bytes."""
    private = kind in {"private_key", "encrypted_private_key", "container_private"}
    known_public = kind == "public_certificate"
    result = {
        "path": "/srv/example/key.pem",
        "sha256": FILE_HASH,
        "kind": kind,
        "private_key": True if private else False if known_public else None,
        "encrypted": True if kind == "encrypted_private_key" else False if private or known_public else None,
        "permissions": "restricted",
        "writable": False,
        "installed_match": False,
        "is_ca_key": False if private or known_public else None,
        "permission_details": [],
        "references": [],
        "certificates": [],
        "key_fingerprints": [KEY_HASH] if kind in {"private_key", "container_private"} else [],
        "error": None,
    }
    result.update(changes)
    return result


def report(*files, **changes):
    """Describe a fresh, complete scan of a declared regular-file scope."""
    result = {
        "schema_version": 1,
        "collector_version": "1.0.0",
        "platform": "linux",
        "observed_at": NOW,
        "scan": {
            "complete": True,
            "limit_reached": False,
            "duration_seconds": 1.5,
            "roots": ["/srv/example"],
            "excluded_paths": [],
            "scanned_files": len(files) + 4,
            "candidate_files": len(files),
            "error_count": 0,
            "skipped_files": 0,
            "content_scan_bytes": 4096,
            "max_file_size": 1024 * 1024,
            "total_read_bytes": 2048,
            "errors": [],
        },
        "files": list(files),
    }
    result.update(changes)
    return result


def approval(file, **changes):
    """Approve one content digest at one literal path through a fixed UTC date."""
    result = {
        "path": file["path"],
        "sha256": file["sha256"],
        "expires": "2026-01-16",
        "owner": "Example service team",
        "reason": "Required service deployment input",
        "allow_ca_key": False,
        "allow_duplicate": False,
    }
    result.update(changes)
    return result


def parsed(check, data):
    return check.parse_certificate_hygiene([[json.dumps(data)]])


def result(check, data, service="findings", params=None):
    section = parsed(check, data)
    function = getattr(check, "check_certificate_hygiene_" + service)
    return next(function({} if params is None else params, section))


def test_services_remain_discoverable_on_initial_failure(check):
    section = check.parse_certificate_hygiene([])
    assert len(list(check.discover_certificate_hygiene(section))) == 1
    assert check.check_plugin_certificate_hygiene_scan.service_name == "Certificate file scan"
    assert check.check_plugin_certificate_hygiene_findings.service_name == "Certificate file security"
    for plugin in (check.check_plugin_certificate_hygiene_scan,
                   check.check_plugin_certificate_hygiene_findings):
        assert plugin.check_ruleset_name == "certificate_hygiene"
        assert plugin.sections == ["certificate_hygiene"]
        assert next(plugin.check_function({}, section)).state == FakeState.UNKNOWN


def test_fresh_valid_zero_candidate_scan_is_distinct_from_missing_report(check):
    data = report()
    assert result(check, data, "scan").state == FakeState.OK
    assert result(check, data).state == FakeState.OK
    assert result(check, {}).state == FakeState.UNKNOWN


@pytest.mark.parametrize("table", [
    [], [[]], [[""]], [["null"]], [["{}"]], [["[]"]], [["{not-json"]],
    [["{}", "{}"]], [["{}"], ["{}"]], [[123]],
    [['{"schema_version":1,"schema_version":1}']],
])
def test_malformed_and_empty_sections_never_report_success(check, table):
    section = check.parse_certificate_hygiene(table)
    assert "error" in section
    for function in (check.check_certificate_hygiene_scan,
                     check.check_certificate_hygiene_findings):
        finding = next(function({}, section))
        assert finding.state == FakeState.UNKNOWN
        assert "{not-json" not in finding.summary


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(schema_version=True),
    lambda d: d.update(schema_version=2),
    lambda d: d.update(platform="unsupported"),
    lambda d: d.update(observed_at=True),
    lambda d: d.update(observed_at=-1),
    lambda d: d.update(observed_at=float("nan")),
    lambda d: d.update(observed_at=float("inf")),
    lambda d: d.update(collector_version="x" * 65),
    lambda d: d["scan"].update(complete=1),
    lambda d: d["scan"].update(limit_reached="false"),
    lambda d: d["scan"].update(scanned_files=True),
    lambda d: d["scan"].update(candidate_files=-1),
    lambda d: d["scan"].update(duration_seconds=float("nan")),
    lambda d: d["scan"].update(roots="all"),
    lambda d: d["scan"].update(roots=[""]),
    lambda d: d["scan"].update(candidate_files=0),
    lambda d: d["scan"].update(scanned_files=0),
    lambda d: d["scan"].update(error_count=0, errors=[{"code": "unreadable"}]),
    lambda d: d["files"][0].update(path=""),
    lambda d: d["files"][0].update(kind="trusted_key"),
    lambda d: d["files"][0].update(sha256="not-a-digest"),
    lambda d: d["files"][0].update(permissions="safe"),
    lambda d: d["files"][0].update(writable=0),
    lambda d: d["files"][0].update(installed_match=1),
    lambda d: d["files"][0].update(references=[""] * 65),
    lambda d: d["files"][0].update(error="unsafe\nline"),
    lambda d: d["files"][0].update(certificates=[certificate(not_after=True)]),
    lambda d: d["files"][0].update(certificates=[certificate(fingerprint="bad")]),
    lambda d: d["files"][0].update(key_fingerprints=["bad"]),
])
def test_invalid_metadata_fails_closed(check, mutate):
    data = report(candidate())
    mutate(data)
    assert "error" in parsed(check, data)
    assert result(check, data).state == FakeState.UNKNOWN


def test_duplicate_json_keys_and_file_paths_are_rejected(check):
    data = report(candidate())
    text = json.dumps(data).replace('"writable": false', '"writable": false, "writable": true')
    assert "error" in check.parse_certificate_hygiene([[text]])
    assert "error" in parsed(check, report(candidate(), candidate()))


def test_section_and_collection_bounds_are_enforced(check, monkeypatch):
    monkeypatch.setattr(check, "MAX_SECTION", 64)
    assert "error" in parsed(check, report())
    monkeypatch.setattr(check, "MAX_SECTION", 4 * 1024 * 1024)
    monkeypatch.setattr(check, "MAX_FILES", 1)
    assert "error" in parsed(check, report(candidate(), candidate(path="/srv/example/other.pem")))
    too_many_certificates = candidate(certificates=[certificate()] * 513)
    assert "error" in parsed(check, report(too_many_certificates))


@pytest.mark.parametrize("kind,facts", [
    ("public_certificate", {"private_key": True}),
    ("public_certificate", {"private_key": None}),
    ("public_certificate", {"key_fingerprints": [KEY_HASH]}),
    ("public_certificate", {"is_ca_key": True}),
    ("private_key", {"private_key": False}),
    ("private_key", {"encrypted": True}),
    ("private_key", {"encrypted": None}),
    ("encrypted_private_key", {"encrypted": False}),
    ("container_private", {"encrypted": True}),
    ("container_unknown", {"private_key": True}),
    ("container_unknown", {"key_fingerprints": [KEY_HASH]}),
    ("unparsed_certificate", {"is_ca_key": True}),
])
def test_contradictory_file_facts_cannot_downgrade_key_risk(check, kind, facts):
    data = report(candidate(kind, **facts))
    assert "error" in parsed(check, data)
    assert result(check, data).state == FakeState.UNKNOWN


def test_known_private_pem_header_preserves_evidence_when_parsing_fails(check):
    file = candidate(encrypted=None, key_fingerprints=[], error="private_key_format_unparsed")
    data = report(file)
    assert "error" not in parsed(check, data)
    assert result(check, data, "scan").state == FakeState.UNKNOWN
    security = result(check, data)
    assert security.state == FakeState.CRIT
    assert "private_key_protection_unknown" in security.details


@pytest.mark.parametrize("kind,expected,code", [
    ("private_key", FakeState.CRIT, "unassigned_private_key"),
    ("encrypted_private_key", FakeState.WARN, "unassigned_encrypted_key"),
    ("container_private", FakeState.CRIT, "unapproved_key_container"),
    ("container_unknown", FakeState.WARN, "container_unknown"),
    ("unparsed_certificate", FakeState.WARN, "unparsed_candidate"),
])
def test_unassigned_sensitive_material_has_explicit_severity(check, kind, expected, code):
    finding = result(check, report(candidate(kind)))
    assert finding.state == expected
    assert code in finding.details


def test_public_certificates_are_not_secrets_and_assignment_warning_is_opt_in(check):
    file = candidate("public_certificate", certificates=[certificate()])
    data = report(file)
    assert result(check, data).state == FakeState.OK
    assert result(check, data, params={"warn_unassigned_public": True}).state == FakeState.WARN
    file["installed_match"] = True
    assert result(check, data, params={"warn_unassigned_public": True}).state == FakeState.OK


@pytest.mark.parametrize("kind", ["private_key", "encrypted_private_key", "container_private", "container_unknown"])
def test_store_match_never_approves_a_private_file_copy(check, kind):
    finding = result(check, report(candidate(kind, installed_match=True)))
    assert finding.state != FakeState.OK


def test_declared_use_does_not_authorize_an_exported_pfx(check):
    file = candidate("container_private", installed_match=True, references=["service:example"])
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "unapproved_key_container" in finding.details


def test_agent_cannot_assign_approval_or_severity(check):
    file = candidate(approved=True, state=0, severity="OK")
    assert result(check, report(file, approved_files=[approval(file)])).state == FakeState.CRIT


@pytest.mark.parametrize("mutate", [
    lambda d: d["scan"].update(complete=False),
    lambda d: d["scan"].update(limit_reached=True),
    lambda d: d["scan"].update(error_count=1),
    lambda d: d["scan"].update(candidate_files=2),
    lambda d: d["scan"].update(roots=[]),
])
def test_incomplete_coverage_keeps_confirmed_critical_findings(check, mutate):
    data = report(candidate())
    mutate(data)
    assert result(check, data, "scan").state == FakeState.UNKNOWN
    finding = result(check, data)
    assert finding.state == FakeState.CRIT
    assert "unassigned_private_key" in finding.details
    data["files"][0] = candidate("public_certificate")
    assert result(check, data).state == FakeState.UNKNOWN


@pytest.mark.parametrize("observed_at", [NOW - 93601, NOW + 301])
def test_stale_or_future_reports_never_hide_confirmed_critical_findings(check, observed_at):
    data = report(candidate(), observed_at=observed_at)
    assert result(check, data, "scan").state == FakeState.CRIT
    assert result(check, data).state == FakeState.CRIT
    data["files"][0] = candidate("public_certificate")
    assert result(check, data).state == FakeState.UNKNOWN


def test_unknown_permissions_and_inspection_failures_are_not_success(check):
    file = candidate(references=["service:example"], permissions="unknown", error="unreadable")
    data = report(file)
    assert result(check, data, "scan").state == FakeState.UNKNOWN
    assert result(check, data).state == FakeState.UNKNOWN


def test_exact_approval_allows_assignment_but_never_changed_content_or_path(check):
    file = candidate()
    data = report(file)
    valid = approval(file)
    assert result(check, data, params={"approved_files": [valid]}).state == FakeState.OK
    for changed in ({"path": "/srv/example/other.pem"}, {"sha256": "d" * 64}):
        wrong = {**valid, **changed}
        assert result(check, data, params={"approved_files": [wrong]}).state == FakeState.CRIT
    assert result(check, data, params={"approved_files": [
        approval(file, sha256=FILE_HASH.upper())
    ]}).state == FakeState.OK


def test_windows_approval_path_remains_literal_and_case_sensitive(check):
    file = candidate(path=r"C:\Example\key.pem")
    data = report(file, platform="windows")
    assert result(check, data, params={"approved_files": [approval(file)]}).state == FakeState.OK
    assert result(check, data, params={"approved_files": [
        approval(file, path=r"C:\Example\KEY.pem")
    ]}).state == FakeState.CRIT


def test_approval_expires_at_end_of_declared_utc_date(check, monkeypatch):
    file = candidate()
    params = {"approved_files": [approval(file, expires="2026-01-15")]}
    cutoff = datetime(2026, 1, 16, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(check.time, "time", lambda: cutoff - 1)
    assert result(check, report(file, observed_at=cutoff - 1), params=params).state == FakeState.OK
    monkeypatch.setattr(check.time, "time", lambda: cutoff)
    finding = result(check, report(file, observed_at=cutoff), params=params)
    assert finding.state == FakeState.CRIT
    assert "approval_expired" in finding.details
    assert "unassigned_private_key" in finding.details


def test_expired_approval_remains_visible_after_the_file_is_removed(check):
    old = candidate()
    finding = result(check, report(), params={"approved_files": [
        approval(old, expires="2026-01-14")
    ]})
    assert finding.state == FakeState.WARN
    assert "approval_expired" in finding.details


@pytest.mark.parametrize("change", [
    {"path": "relative.pem"}, {"sha256": "not-a-hash"}, {"owner": ""},
    {"reason": ""}, {"expires": "2026-02-30"}, {"expires": "2099"},
    {"allow_ca_key": "yes"}, {"allow_duplicate": 1},
])
def test_invalid_approval_disables_exceptions_without_masking_key_risk(check, change):
    file = candidate()
    bad = {**approval(file), **change}
    params = {"approved_files": [bad]}
    assert result(check, report(file), "scan", params=params).state == FakeState.UNKNOWN
    finding = result(check, report(file), params=params)
    assert finding.state == FakeState.CRIT
    assert "invalid policy" in finding.summary


def test_duplicate_approvals_fail_closed(check):
    file = candidate()
    params = {"approved_files": [approval(file), approval(file)]}
    assert result(check, report(file), params=params).state == FakeState.CRIT
    assert result(check, report(file), "scan", params=params).state == FakeState.UNKNOWN


@pytest.mark.parametrize("params", [
    {"max_age": 0}, {"max_age": True}, {"minimum_rsa_bits": 1024},
    {"expiry_warning_days": 5, "expiry_critical_days": 7},
    {"max_details": 0}, {"max_details": 201},
    {"warn_unassigned_public": "false"}, {"approved_files": {}},
])
def test_invalid_policy_never_changes_confirmed_danger_to_unknown_or_ok(check, params):
    data = report(candidate())
    assert result(check, data, "scan", params=params).state == FakeState.UNKNOWN
    assert result(check, data, params=params).state == FakeState.CRIT
    assert result(check, report(), params=params).state == FakeState.UNKNOWN


@pytest.mark.parametrize("exposure,code", [
    ({"permissions": "exposed"}, "key_exposure"),
    ({"writable": True}, "file_replaceable"),
])
@pytest.mark.parametrize("authorization", ["approval", "declared_use"])
def test_assignment_authorization_never_bypasses_unsafe_permissions(check, exposure, code, authorization):
    file = candidate(**exposure)
    params = {}
    if authorization == "approval":
        params["approved_files"] = [approval(file, allow_ca_key=True, allow_duplicate=True)]
    else:
        file["references"] = ["service:example"]
    finding = result(check, report(file), params=params)
    assert finding.state == FakeState.CRIT
    assert code in finding.details


def test_replaceable_public_certificate_is_still_critical(check):
    file = candidate("public_certificate", writable=True, installed_match=True)
    finding = result(check, report(file), params={"approved_files": [approval(file)]})
    assert finding.state == FakeState.CRIT
    assert "file_replaceable" in finding.details


def test_matching_ca_private_key_requires_separate_role_permission(check):
    file = candidate(certificates=[certificate(is_ca=True)], references=["service:example"])
    params = {"approved_files": [approval(file)]}
    finding = result(check, report(file), params=params)
    assert finding.state == FakeState.CRIT
    assert "ca_private_key" in finding.details
    params["approved_files"][0]["allow_ca_key"] = True
    assert result(check, report(file), params=params).state == FakeState.OK


def test_explicit_ca_key_flag_also_requires_role_approval(check):
    file = candidate(is_ca_key=True, references=["service:example"])
    assert result(check, report(file)).state == FakeState.CRIT


def test_mixed_leaf_and_ca_chain_bundle_is_not_mistaken_for_ca_private_key(check):
    leaf = certificate()
    ca = certificate(fingerprint="d" * 64, key_fingerprint="e" * 64, is_ca=True)
    file = candidate(certificates=[leaf, ca], references=["service:example"])
    finding = result(check, report(file))
    assert finding.state == FakeState.OK
    assert "ca_private_key" not in finding.details
    file["key_fingerprints"].append("e" * 64)
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "ca_private_key" in finding.details


@pytest.mark.parametrize("same_bytes", [True, False])
def test_duplicate_private_material_detected_across_paths_or_encodings(check, same_bytes):
    first = candidate(references=["service:example"])
    second = candidate(path="/srv/example/backup.key", sha256=FILE_HASH if same_bytes else "d" * 64,
                       references=["service:example"])
    finding = result(check, report(first, second))
    assert finding.state == FakeState.WARN
    assert finding.details.count("duplicate_key_material") == 2


def test_duplicate_exception_covers_only_the_approved_copy(check):
    first = candidate(references=["service:example"])
    second = candidate(path="/srv/example/backup.key", references=["service:example"])
    data = report(first, second)
    params = {"approved_files": [approval(first, allow_duplicate=True)]}
    finding = result(check, data, params=params)
    assert finding.state == FakeState.WARN
    assert finding.details.count("duplicate_key_material") == 1
    assert second["path"] in finding.details
    params["approved_files"].append(approval(second, allow_duplicate=True))
    assert result(check, data, params=params).state == FakeState.OK


def test_duplicate_public_certificates_are_not_duplicate_private_keys(check):
    first = candidate("public_certificate")
    second = candidate("public_certificate", path="/srv/example/chain.crt")
    assert result(check, report(first, second)).state == FakeState.OK


def test_expired_certificate_does_not_make_an_unassigned_private_key_safe(check):
    file = candidate(certificates=[certificate(not_after=NOW - DAY)])
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "unassigned_private_key" in finding.details


@pytest.mark.parametrize("days,state", [
    (-1, FakeState.CRIT), (0, FakeState.CRIT), (7, FakeState.CRIT),
    (8, FakeState.WARN), (30, FakeState.WARN), (31, FakeState.OK),
])
def test_declared_certificate_expiry_thresholds_are_inclusive(check, days, state):
    file = candidate("public_certificate", certificates=[certificate(not_after=NOW + days * DAY)],
                     references=["service:example"])
    assert result(check, report(file)).state == state


def test_file_approval_cannot_suppress_declared_certificate_expiry(check):
    file = candidate(certificates=[certificate(not_after=NOW - 1)], references=["service:example"])
    finding = result(check, report(file), params={"approved_files": [approval(file)]})
    assert finding.state == FakeState.CRIT
    assert "certificate_expired" in finding.details


def test_not_yet_valid_declared_certificate_is_critical(check):
    file = candidate("public_certificate", certificates=[certificate(not_before=NOW + 1)],
                     references=["service:example"])
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "certificate_not_yet_valid" in finding.details


@pytest.mark.parametrize("facts", [
    {"key_type": "RSA", "key_bits": 1024},
    {"key_type": "EC", "key_bits": 192},
    {"key_type": "DSA", "key_bits": 2048},
    {"signature_hash": "SHA-1"}, {"signature_hash": "md5"},
])
def test_approval_never_hides_legacy_certificate_crypto(check, facts):
    file = candidate(certificates=[certificate(**facts)], references=["service:example"])
    finding = result(check, report(file), params={"approved_files": [approval(file)]})
    assert finding.state == FakeState.WARN
    assert "weak_certificate_crypto" in finding.details


def test_all_certificates_in_a_mixed_bundle_are_checked(check):
    file = candidate(
        certificates=[certificate(), certificate(fingerprint="d" * 64, not_after=NOW - DAY)],
        references=["service:example"],
    )
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "certificate_expired" in finding.details


def test_host_controlled_labels_cannot_inject_lines_markup_or_perfdata(check):
    hostile = "name\n0 injected\r\t\x00|metric=1<b>\u2028\u2029"
    file = candidate(path="/srv/" + hostile)
    data = report(file, collector_version=hostile)
    data["scan"]["roots"] = ["/srv/" + hostile]
    data["scan"]["excluded_paths"] = ["/skip/" + hostile]
    data["scan"]["errors"] = [{"code": "unreadable", "path": hostile}]
    data["scan"]["error_count"] = 1
    for service in ("scan", "findings"):
        finding = result(check, data, service)
        assert hostile not in finding.details
        assert "\n0 injected" not in finding.details
        assert "\n" not in finding.summary
        for char in ("\r", "\t", "\x00", "|", "<", ">", "\u2028", "\u2029"):
            assert char not in finding.summary
            assert char not in finding.details


def test_detail_limit_does_not_hide_total_finding_counts(check):
    files = [candidate(path="/srv/" + "x" * 3000 + str(i)) for i in range(20)]
    section = parsed(check, report(*files))
    output = list(check.check_certificate_hygiene_findings({"max_details": 2}, section))
    finding = next(entry for entry in output if entry.api_type == "Result")
    metrics = {entry.args[0]: entry.args[1] for entry in output if entry.api_type == "Metric"}
    assert finding.state == FakeState.CRIT
    assert metrics["certificate_critical_findings"] == 20
    assert metrics["certificate_sensitive_files"] == 20
    assert finding.details.count("[CRIT]") == 2
    assert "further findings" in finding.details
    assert len(finding.details) < 2000


def test_report_and_policy_objects_are_not_mutated_by_checks(check):
    file = candidate()
    data = report(file)
    params = {"approved_files": [approval(file)]}
    original_data = copy.deepcopy(data)
    original_params = copy.deepcopy(params)
    for service in ("scan", "findings"):
        assert result(check, data, service, params).state == FakeState.OK
    assert data == original_data
    assert params == original_params


@pytest.mark.parametrize("data", [report(), report(candidate()), {"schema_version": 0}])
def test_both_services_are_discovered_without_file_items_or_findings(check, data):
    """Both service registrations discover once even on empty or failed data."""
    section = parsed(check, data)
    for plugin in (check.check_plugin_certificate_hygiene_scan,
                   check.check_plugin_certificate_hygiene_findings):
        services = list(plugin.discovery_function(section))
        assert len(services) == 1
        assert services[0].api_type == "Service"
        assert services[0].args == ()
        assert len(list(plugin.discovery_function(section))) == 1


def test_unknown_key_protection_never_claims_proven_plaintext(check):
    """Unknown encryption stays distinct while retaining conservative critical state."""
    file = candidate(encrypted=None, error="private_key_format_unparsed")
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert "private_key_protection_unknown" in finding.details
    assert "private key protection is unknown" in finding.details
    assert "unencrypted private key" not in finding.details
    assert check._material_class(file) == "unknown_protection"


def test_classification_inventory_distinguishes_public_plain_encrypted_unknown(check):
    """All files receive a content classification even when public material is OK."""
    files = [
        candidate("public_certificate", path="/srv/example/public.crt"),
        candidate(path="/srv/example/plain.key"),
        candidate("encrypted_private_key", path="/srv/example/encrypted.key"),
        candidate(path="/srv/example/unknown.key", encrypted=None, error="unparsed_key"),
        candidate("container_unknown", path="/srv/example/opaque.pfx"),
    ]
    finding = result(check, report(*files))
    assert "1 certificate-only files; 1 keys without a supplied password; 1 encrypted keys; 1 keys with unknown protection; 1 unresolved files" in finding.details
    assert "no private key identified in this file" in finding.details
    for file in files:
        assert file["path"] in finding.details


@pytest.mark.parametrize("sources", [["index"], ["filesystem"], ["index", "filesystem"]])
def test_findings_from_either_search_source_survive(check, sources):
    """Search sources are a union, never a requirement for agreement."""
    file = candidate(discovery_sources=sources)
    finding = result(check, report(file))
    assert finding.state == FakeState.CRIT
    assert finding.details.count("[CRIT] unassigned_private_key") == 1
    assert "found by " in finding.details
    for source in sources:
        assert source in finding.details


@pytest.mark.parametrize("sources", [[], ["index", "index"], ["remote"], ["index", "filesystem", "index"], "index"])
def test_untrusted_search_source_metadata_is_rejected(check, sources):
    assert "error" in parsed(check, report(candidate(discovery_sources=sources)))


@pytest.mark.parametrize("status", ["disabled", "unavailable", "used", "failed"])
def test_index_status_is_advisory_and_cannot_mask_full_scan_coverage(check, status):
    data = report()
    data["scan"]["index"] = {"provider": "plocate", "status": status, "candidates": 4, "inspected": 2}
    data["scan"]["limits"] = {"max_seconds": 1800, "max_files": 2000000,
                               "max_candidates": 5000, "max_read_bytes": 8589934592}
    finding = result(check, data, "scan")
    assert finding.state == FakeState.OK
    assert "Advisory priority only" in finding.details
    assert "8589934592 bytes read budget" in finding.details
    data["scan"]["complete"] = False
    assert result(check, data, "scan").state == FakeState.UNKNOWN


@pytest.mark.parametrize("change", [
    {"provider": "external"}, {"status": "complete"}, {"candidates": 2049},
    {"inspected": 5}, {"candidates": True},
])
def test_malformed_index_metadata_fails_closed(check, change):
    data = report()
    data["scan"]["index"] = {"provider": "plocate", "status": "used", "candidates": 4, "inspected": 2, **change}
    assert "error" in parsed(check, data)


@pytest.mark.parametrize("key,value", [
    ("max_seconds", 7201), ("max_files", 10000001),
    ("max_candidates", 5001), ("max_read_bytes", 68719476737),
    ("max_seconds", 0), ("max_read_bytes", True),
])
def test_effective_budget_metadata_is_bounded(check, key, value):
    data = report()
    data["scan"]["limits"] = {"max_seconds": 300, "max_files": 500000,
                               "max_candidates": 1000, "max_read_bytes": 1073741824, key: value}
    assert "error" in parsed(check, data)


def test_different_paths_with_same_key_are_not_deduplicated_as_search_overlap(check):
    first = candidate(path="/srv/example/first.key", discovery_sources=["index"])
    second = candidate(path="/srv/example/second.key", discovery_sources=["filesystem"])
    finding = result(check, report(first, second))
    assert finding.details.count("duplicate_key_material") == 2
    assert first["path"] in finding.details and second["path"] in finding.details



def targeted_approval(file, *codes, **changes):
    """Use the common six-field Bakery/central targeted acceptance contract."""
    entry = approval(file)
    entry.pop("allow_ca_key")
    entry.pop("allow_duplicate")
    entry["finding_codes"] = list(codes)
    entry.update(changes)
    return entry


@pytest.mark.parametrize("source", ["host", "check"])
def test_targeted_approval_accepts_only_selected_code_and_retains_audit(check, source):
    file = candidate(permissions="exposed")
    entry = targeted_approval(file, "unassigned_private_key")
    data = report(file, approved_files=[entry] if source == "host" else [])
    params = {} if source == "host" else {"approved_files": [entry]}
    finding = result(check, data, params=params)
    assert finding.state == FakeState.CRIT
    assert "[CRIT] key_exposure" in finding.details
    assert "[ACCEPTED; original CRIT] unassigned_private_key" in finding.details
    assert "1 accepted findings" in finding.summary
    assert entry["owner"] in finding.details and entry["reason"] in finding.details
    assert entry["expires"] in finding.details and FILE_HASH in finding.details
    entry["finding_codes"].append("key_exposure")
    finding = result(check, data, params=params)
    assert finding.state == FakeState.OK
    assert "2 accepted findings" in finding.summary
    assert "[ACCEPTED; original CRIT] key_exposure" in finding.details


@pytest.mark.parametrize("changes", [
    {"sha256": "d" * 64}, {"path": "/srv/example/another.key"}, {"sha256": None},
])
def test_targeted_approval_never_accepts_changed_unhashed_or_other_file(check, changes):
    file = candidate()
    entry = targeted_approval(file, "unassigned_private_key")
    file.update(changes)
    finding = result(check, report(file, approved_files=[entry]))
    assert finding.state == FakeState.CRIT
    assert "[CRIT] unassigned_private_key" in finding.details
    assert "ACCEPTED" not in finding.details


def test_targeted_acceptance_does_not_inherit_legacy_assignment_or_ca_switches(check):
    file = candidate(is_ca_key=True)
    entry = targeted_approval(file, "ca_private_key", allow_ca_key=True, allow_duplicate=True)
    finding = result(check, report(file), params={"approved_files": [entry]})
    assert finding.state == FakeState.CRIT
    assert "[CRIT] unassigned_private_key" in finding.details
    assert "[ACCEPTED; original CRIT] ca_private_key" in finding.details


def test_targeted_duplicate_acceptance_applies_only_to_selected_path(check):
    first = candidate(references=["declared:service"])
    second = candidate(path="/srv/example/key-copy.pem", references=["declared:service"])
    entry = targeted_approval(first, "duplicate_key_material")
    finding = result(check, report(first, second, approved_files=[entry]))
    assert finding.state == FakeState.WARN
    assert "[WARN] duplicate_key_material: " + second["path"] in finding.details
    assert "[ACCEPTED; original WARN] duplicate_key_material: " + first["path"] in finding.details


@pytest.mark.parametrize("source", ["host", "check"])
def test_targeted_windows_matching_is_case_insensitive_without_affecting_other_copies(check, source):
    file = candidate(path=r"C:\Example\KEY.pem")
    entry = targeted_approval(file, "unassigned_private_key", path=r"c:\example\key.pem")
    data = report(file, platform="windows", approved_files=[entry] if source == "host" else [])
    params = {} if source == "host" else {"approved_files": [entry]}
    assert result(check, data, params=params).state == FakeState.OK
    data["files"][0]["path"] = r"C:\Other\key.pem"
    assert result(check, data, params=params).state == FakeState.CRIT


@pytest.mark.parametrize("change", [
    {"finding_codes": []}, {"finding_codes": ["not_a_finding"]},
    {"finding_codes": ["approval_expired"]}, {"finding_codes": ["runtime_limit"]},
    {"finding_codes": ["unassigned_private_key"] * 2}, {"finding_codes": [True]},
    {"finding_codes": [{}]}, {"path": "/srv/*/key.pem"}, {"path": "/srv/../key.pem"},
    {"path": "/"}, {"sha256": "a" * 63}, {"reason": " "}, {"owner": "bad\nowner"},
    {"expires": "2026-02-30"}, {"expires": "2026-2-1"}, {"allow_ca_key": True},
    {"accepted": True}, {"state": 0},
])
def test_invalid_targeted_host_approval_cannot_hide_critical_file_evidence(check, change):
    file = candidate()
    entry = targeted_approval(file, "unassigned_private_key", **change)
    finding = result(check, report(file, approved_files=[entry]))
    assert finding.state == FakeState.CRIT
    assert "invalid policy" in finding.summary
    assert "[CRIT] unassigned_private_key" in finding.details
    assert "ACCEPTED" not in finding.details


@pytest.mark.parametrize("declarations", [None, True, 1, {}, "approved", [None], [True]])
def test_invalid_host_approval_block_preserves_confirmed_risk(check, declarations):
    data = report(candidate(), approved_files=declarations)
    assert "error" not in parsed(check, data)
    finding = result(check, data)
    assert finding.state == FakeState.CRIT
    assert "invalid policy" in finding.summary


def test_targeted_host_approvals_expire_using_server_time_and_remain_visible(check, monkeypatch):
    file = candidate()
    entry = targeted_approval(file, "unassigned_private_key", expires="2026-01-15")
    data = report(file, approved_files=[entry])
    assert result(check, data).state == FakeState.OK
    midnight = datetime(2026, 1, 16, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(check.time, "time", lambda: midnight)
    data["observed_at"] = midnight
    finding = result(check, data)
    assert finding.state == FakeState.CRIT
    assert "approval_expired" in finding.details
    assert "ACCEPTED" not in finding.details
    data["files"] = []
    data["scan"]["candidate_files"] = 0
    assert result(check, data).state == FakeState.WARN


def test_identical_central_and_baked_acceptances_count_once(check):
    file = candidate()
    entry = targeted_approval(file, "unassigned_private_key")
    data = report(file, approved_files=[entry])
    params = {"approved_files": [{**entry, "owner": "Central owner"}]}
    section = parsed(check, data)
    output = list(check.check_certificate_hygiene_findings(params, section))
    assert output[0].state == FakeState.OK
    assert output[0].details.count("[ACCEPTED") == 1
    assert "Central owner" in output[0].details
    metrics = {item.args[0]: item.args[1] for item in output if item.api_type == "Metric"}
    assert metrics["certificate_critical_findings"] == 0
    assert metrics["certificate_accepted_findings"] == 1


def test_duplicate_baked_declarations_fail_closed(check):
    file = candidate()
    entry = targeted_approval(file, "unassigned_private_key")
    finding = result(check, report(file, approved_files=[entry, entry]))
    assert finding.state == FakeState.CRIT and "invalid policy" in finding.summary


def test_fully_hashed_false_positive_can_accept_its_own_inspection_gap(check):
    file = candidate("unparsed_certificate", error="pem_format_unparsed", permissions="unknown")
    entry = targeted_approval(file, "unparsed_candidate", "inspection_failed", "permissions_unknown")
    data = report(file, approved_files=[entry])
    data["scan"].update(complete=False, error_count=2, errors=[
        {"code": "pem_format_unparsed", "path": file["path"]},
        {"code": "acl_unavailable", "path": file["path"]},
    ])
    before = copy.deepcopy(data)
    finding = result(check, data)
    health = result(check, data, "scan")
    assert finding.state == health.state == FakeState.OK
    assert "3 accepted findings" in finding.summary
    assert "accepted file assessment" in health.summary
    assert "raw scan errors retained" in health.details
    assert data == before
    entry["finding_codes"].remove("permissions_unknown")
    assert result(check, data).state == FakeState.UNKNOWN
    assert result(check, data, "scan").state == FakeState.UNKNOWN


@pytest.mark.parametrize("extra", ["runtime", "stale", "missing_errors", "other_path", "unknown_abort"])
def test_file_acceptances_do_not_hide_independent_scan_failures(check, extra):
    file = candidate("unparsed_certificate", error="pem_format_unparsed")
    entry = targeted_approval(file, "unparsed_candidate", "inspection_failed")
    data = report(file, approved_files=[entry])
    data["scan"].update(complete=False, error_count=1, errors=[
        {"code": "pem_format_unparsed", "path": file["path"]},
    ])
    if extra == "runtime":
        data["scan"]["limit_reached"] = True
    elif extra == "stale":
        data["observed_at"] = NOW - 2 * DAY
    elif extra == "missing_errors":
        data["scan"]["error_count"] = 2
    elif extra == "other_path":
        data["scan"]["errors"][0]["path"] = "/not/the/approved/file"
    else:
        data["scan"].update(error_count=0, errors=[])
    assert result(check, data).state == FakeState.UNKNOWN
    assert result(check, data, "scan").state == (FakeState.CRIT if extra == "stale" else FakeState.UNKNOWN)


def test_active_findings_precede_acceptances_when_details_are_bounded(check):
    first = candidate(path="/srv/a.key")
    second = candidate(path="/srv/z.key", sha256="d" * 64, key_fingerprints=["e" * 64])
    entry = targeted_approval(first, "unassigned_private_key")
    finding = result(check, report(first, second, approved_files=[entry]), params={"max_details": 1})
    assert finding.state == FakeState.CRIT
    assert "[CRIT] unassigned_private_key: " + second["path"] in finding.details
    assert "[ACCEPTED" not in finding.details
    assert "1 accepted findings" in finding.summary



def test_unicode_windows_filenames_cannot_share_a_targeted_acceptance(check):
    first = candidate(path="C:\\Example\\İ.key")
    second = candidate(path="C:\\Example\\i\u0307.key")
    entry = targeted_approval(first, "unassigned_private_key", "duplicate_key_material")
    finding = result(check, report(first, second, platform="windows", approved_files=[entry]))
    assert finding.state == FakeState.CRIT
    assert "[CRIT] unassigned_private_key: " + second["path"] in finding.details
    assert "[ACCEPTED; original CRIT] unassigned_private_key: " + first["path"] in finding.details


def test_typo_in_finding_codes_cannot_turn_into_legacy_blanket_approval(check):
    file = candidate()
    entry = approval(file, finding_code="key_exposure")
    finding = result(check, report(file), params={"approved_files": [entry]})
    assert finding.state == FakeState.CRIT
    assert "invalid policy" in finding.summary


@pytest.mark.parametrize("code", [
    "pem_block_limit", "openssl_timeout", "file_limit", "directory_unreadable",
    "der_element_bound", "material_resource_limit", "pfx_resource_limit", "unknown_error",
])
def test_file_acceptance_never_explains_away_limits_or_unknown_scan_errors(check, code):
    file = candidate("unparsed_certificate", error=code)
    entry = targeted_approval(file, "unparsed_candidate", "inspection_failed")
    data = report(file, approved_files=[entry])
    data["scan"].update(complete=False, error_count=1, errors=[{"code": code, "path": file["path"]}])
    assert result(check, data, "scan").state == FakeState.UNKNOWN
    assert result(check, data).state == FakeState.UNKNOWN


def test_targeted_windows_assessment_matching_handles_ascii_case_in_error_paths(check):
    file = candidate("unparsed_certificate", path=r"C:\Example\FILE.pem", error="unsupported_pem_material")
    entry = targeted_approval(file, "unparsed_candidate", "inspection_failed")
    data = report(file, platform="windows", approved_files=[entry])
    data["scan"].update(complete=False, error_count=1, errors=[
        {"code": file["error"], "path": r"c:\example\file.pem"},
    ])
    assert result(check, data, "scan").state == FakeState.OK


@pytest.mark.parametrize("observed_at", [NOW - 2 * DAY, NOW + 301])
def test_invalid_host_approval_cannot_downgrade_stale_or_future_scan_critical(check, observed_at):
    data = report(approved_files=None, observed_at=observed_at)
    finding = result(check, data, "scan")
    assert finding.state == FakeState.CRIT
    assert "invalid policy" in finding.summary
