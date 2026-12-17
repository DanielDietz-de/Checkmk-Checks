"""Exercise bounded Linux collection with ephemeral cryptographic test material.

Private keys are generated only at runtime in temporary directories. Stored
fixtures contain no keys, and all assertions inspect metadata or absence of
key bytes from the serialized report.
"""

from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
import threading
from types import ModuleType, SimpleNamespace

import pytest

PATH = Path(__file__).parents[1] / "src/agents/plugins/mk_certificate_hygiene"


@pytest.fixture
def agent():
    """Import the extensionless entry point without invoking collection."""
    loader = importlib.machinery.SourceFileLoader("certificate_hygiene_linux_tests", str(PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def server(monkeypatch):
    """Load the real server policy behind reversible public-API test doubles."""
    for name in ("cmk", "cmk.agent_based", "cmk.agent_based.v2"):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    api = sys.modules["cmk.agent_based.v2"]
    for name in ("AgentSection", "CheckPlugin", "Metric", "Result", "Service"):
        setattr(api, name, lambda *args, **kwargs: SimpleNamespace(args=args, **kwargs))
    api.State = SimpleNamespace(OK=0, WARN=1, CRIT=2, UNKNOWN=3)
    check_path = PATH.parents[2] / "certificate_hygiene/agent_based/certificate_hygiene.py"
    spec = importlib.util.spec_from_file_location("linux_contract_isolated_check", check_path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


def crypto(*arguments):
    """Run only synthetic test-key operations with an explicit timeout."""
    return subprocess.run(["/usr/bin/openssl", *arguments], capture_output=True,
                          check=True, timeout=30)


@pytest.fixture(scope="module")
def material(tmp_path_factory):
    """Create fresh leaf, CA, encrypted, DER and PKCS12 fixtures for this process."""
    directory = tmp_path_factory.mktemp("certificate-hygiene-crypto")
    for label, ca in (("leaf", "FALSE"), ("ca", "TRUE")):
        crypto("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
               "-subj", "/CN=example.test", "-addext", "basicConstraints=critical,CA:" + ca,
               "-keyout", str(directory / (label + ".key")),
               "-out", str(directory / (label + ".crt")))
    crypto("pkey", "-in", str(directory / "leaf.key"), "-aes-256-cbc",
           "-passout", "pass:synthetic-test", "-out", str(directory / "encrypted.pem"))
    crypto("x509", "-in", str(directory / "leaf.crt"), "-outform", "DER",
           "-out", str(directory / "public.der"))
    crypto("pkey", "-in", str(directory / "leaf.key"), "-outform", "DER",
           "-out", str(directory / "private.der"))
    for name, password in (("empty.pfx", ""), ("protected.pfx", "synthetic-test")):
        crypto("pkcs12", "-export", "-inkey", str(directory / "leaf.key"),
               "-in", str(directory / "leaf.crt"), "-passout", "pass:" + password,
               "-out", str(directory / name))
    crypto("pkcs12", "-export", "-inkey", str(directory / "ca.key"),
           "-in", str(directory / "ca.crt"), "-passout", "pass:",
           "-out", str(directory / "ca.pfx"))
    crypto("pkcs12", "-export", "-nokeys", "-in", str(directory / "leaf.crt"),
           "-passout", "pass:", "-out", str(directory / "public-only.p12"))
    for curve, label in (("prime192v1", "weak-ec"), ("brainpoolP256r1", "unmapped-ec")):
        crypto("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:" + curve,
               "-nodes", "-days", "90", "-sha256", "-subj", "/CN=ec-regression.invalid",
               "-addext", "basicConstraints=critical,CA:FALSE",
               "-keyout", str(directory / (label + ".key")),
               "-out", str(directory / (label + ".crt")))
    return directory


def write(directory, name, data, mode=0o600):
    """Create one synthetic candidate using explicit permissions."""
    path = directory / name
    path.write_bytes(data)
    path.chmod(mode)
    return path


def collect(agent, directory, **overrides):
    """Scan only one temporary test scope."""
    config = {"roots": [str(directory)]}
    config.update(overrides)
    return agent.Collector(config).run()


def record(report, name):
    """Find a metadata record by its synthetic basename."""
    return next(item for item in report["files"] if Path(item["path"]).name == name)


def test_public_certificate_and_der_metadata(agent, material, tmp_path):
    for name in ("leaf.crt", "public.der"):
        write(tmp_path, name, (material / name).read_bytes())
    report = collect(agent, tmp_path)
    assert report["scan"]["complete"]
    pem = record(report, "leaf.crt")
    der = record(report, "public.der")
    assert pem["private_key"] is False
    assert pem["kind"] == "public_certificate"
    assert pem["certificates"][0] == der["certificates"][0]
    certificate = pem["certificates"][0]
    assert certificate["key_type"] == "RSA"
    assert certificate["key_bits"] == 2048
    assert certificate["is_ca"] is False
    assert certificate["signature_hash"] == "sha256"
    assert certificate["not_after"] > time.time()
    assert pem["installed_match"] is None


def test_all_pem_blocks_and_extensionless_backup_keys(agent, material, tmp_path):
    key = (material / "leaf.key").read_bytes()
    cert = (material / "leaf.crt").read_bytes()
    for name, data in (("mixed.crt", cert + key), ("no-extension", key), ("key.bak", key)):
        write(tmp_path, name, data)
    report = collect(agent, tmp_path)
    assert report["scan"]["complete"]
    assert len(report["files"]) == 3
    for item in report["files"]:
        assert item["private_key"] is True
        assert item["kind"] == "private_key"
        assert item["key_fingerprints"]
    assert key.decode() not in agent.encode_report(report)


def test_ca_key_requires_spki_match_not_colocated_chain(agent, material, tmp_path):
    write(tmp_path, "bundle.pem", (material / "leaf.key").read_bytes()
          + (material / "leaf.crt").read_bytes() + (material / "ca.crt").read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "bundle.pem")["is_ca_key"] is False
    write(tmp_path, "ca.key", (material / "ca.key").read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "ca.key")["is_ca_key"] is True
    assert record(report, "bundle.pem")["is_ca_key"] is False


def test_encrypted_and_mixed_plaintext_keys(agent, material, tmp_path):
    encrypted = (material / "encrypted.pem").read_bytes()
    write(tmp_path, "encrypted.pem", encrypted)
    write(tmp_path, "mixed.pem", encrypted + (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "encrypted.pem")["encrypted"] is True
    assert record(report, "encrypted.pem")["kind"] == "encrypted_private_key"
    assert record(report, "mixed.pem")["kind"] == "private_key"
    assert record(report, "mixed.pem")["encrypted"] is False


def test_pkcs12_public_private_protected_and_invalid(agent, material, tmp_path):
    for name in ("empty.pfx", "protected.pfx", "public-only.p12"):
        write(tmp_path, name, (material / name).read_bytes())
    write(tmp_path, "invalid.p12", b"not a certificate container")
    report = collect(agent, tmp_path)
    assert record(report, "empty.pfx")["kind"] == "container_private"
    assert record(report, "empty.pfx")["private_key"] is True
    assert record(report, "public-only.p12")["kind"] == "public_certificate"
    for name in ("protected.pfx", "invalid.p12"):
        item = record(report, name)
        assert item["kind"] == "container_unknown"
        assert item["private_key"] is None and item["encrypted"] is None


def test_backup_suffixes_and_jks_magic(agent, material, tmp_path):
    write(tmp_path, "export.pfx.bak", (material / "empty.pfx").read_bytes())
    write(tmp_path, "unknown-name", b"\xfe\xed\xfe\xed" + b"\x00" * 128)
    report = collect(agent, tmp_path)
    assert record(report, "export.pfx.bak")["kind"] == "container_private"
    assert record(report, "unknown-name")["kind"] == "container_unknown"


def test_der_key_and_trailing_der_are_not_public_only(agent, material, tmp_path):
    write(tmp_path, "private.der", (material / "private.der").read_bytes())
    write(tmp_path, "ambiguous.der", (material / "public.der").read_bytes() + b"hidden trailing data")
    report = collect(agent, tmp_path)
    assert record(report, "private.der")["kind"] == "private_key"
    assert record(report, "ambiguous.der")["kind"] == "unparsed_certificate"
    assert not report["scan"]["complete"]


def test_permissions_broad_read_and_writable_parent(agent, material, tmp_path):
    parent = tmp_path / "unsafe"
    parent.mkdir(mode=0o777)
    parent.chmod(0o777)
    write(tmp_path, "public-key-copy.key", (material / "leaf.key").read_bytes(), 0o644)
    write(parent, "protected.key", (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "public-key-copy.key")["permissions"] == "exposed"
    protected = record(report, "protected.key")
    assert protected["writable"]
    assert "writable_parent_path" in protected["permission_details"]


def test_acl_effective_mask_and_named_user_access(agent, monkeypatch):
    header = struct.pack("<I", 2)
    entries = [(1, 6, 0xFFFFFFFF), (2, 4, 12345), (4, 0, 0xFFFFFFFF),
               (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)]
    raw = header + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    monkeypatch.setattr(agent.os, "getxattr", lambda *_args: raw)
    readable, writable, _details = agent.acl_access(1, 1000, 1000, 0o600, {0})
    assert readable and not writable
    entries[3] = (16, 0, 0xFFFFFFFF)
    raw = header + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    readable, writable, _details = agent.acl_access(1, 1000, 1000, 0o600, {0})
    assert not readable and not writable


def test_acl_failure_cannot_publish_restricted_success(agent, material, tmp_path, monkeypatch):
    write(tmp_path, "key.pem", (material / "leaf.key").read_bytes())
    def denied(*_args):
        raise PermissionError
    monkeypatch.setattr(agent.os, "getxattr", denied)
    report = collect(agent, tmp_path)
    assert not report["scan"]["complete"]
    assert record(report, "key.pem")["permissions"] == "unknown"


def test_symlinks_and_fifo_never_follow_or_block(agent, material, tmp_path):
    target = write(tmp_path, "real.key", (material / "leaf.key").read_bytes())
    (tmp_path / "alias.key").symlink_to(target)
    os.mkfifo(tmp_path / "pipe.pem")
    before = time.monotonic()
    report = collect(agent, tmp_path)
    assert time.monotonic() - before < 10
    assert len(report["files"]) == 1
    assert report["scan"]["skipped_files"] == 2


def test_declared_reference_is_explicit_and_never_store_match(agent, material, tmp_path):
    path = write(tmp_path, "server.key", (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path, known_used_files=[{"path": str(path), "purpose": "test service"}])
    item = record(report, "server.key")
    assert item["references"] == ["declared:test service"]
    assert item["installed_match"] is None


@pytest.mark.parametrize("value", [{"roots": []}, {"max_files": True}, {"unknown": 1},
                                    {"excluded_paths": ["/"]},
                                    {"known_used_files": [{"path": "/x", "purpose": ""}]}])
def test_invalid_configuration_rejected(agent, value):
    with pytest.raises(agent.ScanError):
        agent.validate_config(value)


def test_duplicate_json_and_unsafe_config_rejected(agent, tmp_path):
    with pytest.raises(agent.ScanError):
        agent.bounded_json('{"roots":"auto","roots":[]}')
    config = tmp_path / "config.json"
    config.write_text('{"roots":["' + str(tmp_path) + '"]}')
    config.chmod(0o666)
    with pytest.raises(agent.ScanError):
        agent.load_config(str(config), explicit=True)
    config.chmod(0o600)
    assert agent.load_config(str(config), explicit=True)["roots"] == [str(tmp_path)]
    alias = tmp_path / "alias.json"
    alias.symlink_to(config)
    with pytest.raises(OSError):
        agent.load_config(str(alias), explicit=True)


def test_scan_bounds_are_visible_and_retain_observed_key(agent, material, tmp_path):
    key = (material / "leaf.key").read_bytes()
    write(tmp_path, "a.key", key)
    write(tmp_path, "b.key", key)
    report = collect(agent, tmp_path, max_candidates=1)
    assert len(report["files"]) == 1
    assert report["scan"]["limit_reached"]
    assert not report["scan"]["complete"]
    assert report["scan"]["candidate_files"] == 2


def test_oversized_candidate_keeps_known_private_evidence(agent, material, tmp_path):
    write(tmp_path, "oversized.pem", (material / "leaf.key").read_bytes() + b" " * 16384)
    report = collect(agent, tmp_path, max_file_size=4096, content_scan_bytes=1024)
    item = record(report, "oversized.pem")
    assert item["sha256"] is None
    assert item["private_key"] is True
    assert not report["scan"]["complete"]


def test_read_budget_and_deadline_never_ok(agent, tmp_path):
    write(tmp_path, "ordinary", b"x" * 4096)
    report = collect(agent, tmp_path, max_read_bytes=1024)
    assert report["scan"]["limit_reached"]
    collector = agent.Collector({"roots": [str(tmp_path)]})
    collector.deadline = 0
    assert not collector.run()["scan"]["complete"]


def test_missing_root_cannot_be_empty_success(agent, tmp_path):
    report = collect(agent, tmp_path / "missing")
    assert not report["scan"]["complete"]
    assert report["scan"]["error_count"] == 1


def test_filename_and_config_failure_cannot_inject_agent_sections(agent, material, tmp_path):
    name = "strange\n<<<fake>>>\n.key"
    write(tmp_path, name, (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    encoded = agent.encode_report(report)
    assert "\n" not in encoded and "\r" not in encoded
    failed = subprocess.run([sys.executable, str(PATH), "--config", str(tmp_path / "absent")],
                            capture_output=True, text=True, timeout=10)
    assert failed.returncode == 0
    lines = failed.stdout.splitlines()
    assert len(lines) == 2 and lines[0] == "<<<certificate_hygiene:sep(0)>>>"
    assert not json.loads(lines[1])["scan"]["complete"]
    assert failed.stderr == ""


def test_openssl_output_bound_and_report_bound(agent, monkeypatch):
    with pytest.raises(agent.ScanError, match="output_bound"):
        agent.openssl(["rand", "1048576"], b"", timeout=5)
    report = agent.Collector({}).report
    report["files"] = [{"path": "x" * 4096} for _ in range(10)]
    monkeypatch.setattr(agent, "MAX_REPORT", 8192)
    encoded = agent.encode_report(report)
    assert len(encoded) <= 8192
    assert not json.loads(encoded)["scan"]["complete"]


def test_scope_and_mount_parse_failure_are_explicit(agent, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "mount_exclusions", lambda _acls: [str(tmp_path)])
    report = collect(agent, tmp_path)
    assert not report["scan"]["complete"]
    assert report["scan"]["errors"][0]["code"] == "requested_root_excluded"


def test_binary_envelopes_detected_without_extensions(agent, material, tmp_path):
    for name, fixture in (("binary-key-backup", "private.der"),
                          ("binary-public-copy", "public.der"),
                          ("binary-container-copy", "empty.pfx")):
        write(tmp_path, name, (material / fixture).read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "binary-key-backup")["kind"] == "private_key"
    assert record(report, "binary-public-copy")["kind"] == "public_certificate"
    assert record(report, "binary-container-copy")["kind"] == "container_private"
    assert record(report, "binary-container-copy")["encrypted"] is False


def test_positive_private_evidence_survives_unparsed_format_and_block_limit(agent, material, tmp_path):
    opening = b"-----BEGIN " + b"OPENSSH PRIVATE KEY" + b"-----\n"
    closing = b"-----END " + b"OPENSSH PRIVATE KEY" + b"-----\n"
    write(tmp_path, "unsupported.pem", opening + b"badsyntheticdata\n" + closing)
    write(tmp_path, "too-many.pem", (material / "leaf.crt").read_bytes() * 65
          + (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    for name in ("unsupported.pem", "too-many.pem"):
        item = record(report, name)
        assert item["kind"] == "private_key"
        assert item["private_key"] is True
        assert item["encrypted"] is None
        assert item["error"]
    assert not report["scan"]["complete"]


def test_pkcs12_trailing_data_not_accepted_as_public_only(agent, material, tmp_path):
    write(tmp_path, "ambiguous.p12", (material / "public-only.p12").read_bytes() + b"trailing")
    report = collect(agent, tmp_path)
    assert record(report, "ambiguous.p12")["kind"] == "container_unknown"
    assert not report["scan"]["complete"]


def test_total_certificate_limit_keeps_confirmed_private_evidence(agent, material, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_CERTIFICATES", 2)
    write(tmp_path, "bundle.pem", (material / "leaf.crt").read_bytes() * 3
          + (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    item = record(report, "bundle.pem")
    assert item["kind"] == "private_key"
    assert item["private_key"] is True
    assert item["key_fingerprints"]
    assert len(item["certificates"]) == 2
    assert item["error"] == "certificate_count_limit"
    assert report["scan"]["limit_reached"]
    assert not report["scan"]["complete"]


def test_unverified_acl_model_never_claims_restricted(agent, material, tmp_path, monkeypatch):
    write(tmp_path, "leaf.key", (material / "leaf.key").read_bytes())

    def inventory(acls):
        acls.append(str(tmp_path))
        return []

    monkeypatch.setattr(agent, "mount_exclusions", inventory)
    report = collect(agent, tmp_path)
    assert record(report, "leaf.key")["permissions"] == "unknown"
    assert not report["scan"]["complete"]


def test_real_reports_pass_server_payload_contract(agent, material, tmp_path, monkeypatch, server):
    for name in ("leaf.key", "leaf.crt", "encrypted.pem", "empty.pfx", "protected.pfx"):
        write(tmp_path, name, (material / name).read_bytes())
    write(tmp_path, "unknown.jks", b"\xfe\xed\xfe\xed" + b"\x00" * 32)
    report = collect(agent, tmp_path)
    validated = server._payload(json.loads(agent.encode_report(report)))
    assert len(validated["files"]) == len(report["files"])
    assert validated["scan"]["complete"] is True
    monkeypatch.setattr(agent, "CERT_LIMIT", 1)
    write(tmp_path, "many.pem", (material / "leaf.crt").read_bytes() * 2
          + (material / "leaf.key").read_bytes())
    limited = collect(agent, tmp_path)
    assert server._payload(json.loads(agent.encode_report(limited)))["scan"]["complete"] is False


def test_candidate_config_matches_server_limit(agent):
    with pytest.raises(agent.ScanError):
        agent.validate_config({"max_candidates": 5001})


def test_scope_metadata_alone_is_output_bounded(agent, monkeypatch):
    monkeypatch.setattr(agent, "MAX_REPORT", 8192)
    report = agent.Collector({"roots": ["/safe"]}).report
    report["scan"]["excluded_paths"] = ["/" + ("x" * 4095)] * 1024
    encoded = agent.encode_report(report)
    assert len(encoded.encode("ascii")) <= 8192
    assert json.loads(encoded)["scan"]["complete"] is False
    assert json.loads(encoded)["scan"]["errors"][0]["code"] == "report_size_limit"


def test_permission_race_retains_key_but_invalidates_hash(agent, material, tmp_path, monkeypatch):
    candidate = write(tmp_path, "race.key", (material / "leaf.key").read_bytes())
    original = agent.acl_access

    def changing_acl(descriptor, owner, group, mode, allowed_groups, directory=False):
        if not directory:
            candidate.chmod(0o644)
        return original(descriptor, owner, group, mode, allowed_groups, directory)

    monkeypatch.setattr(agent, "acl_access", changing_acl)
    report = collect(agent, tmp_path)
    item = record(report, "race.key")
    assert item["private_key"] is True
    assert item["sha256"] is None
    assert item["permissions"] == "unknown"
    assert item["error"] == "file_changed_after_metadata"
    assert not report["scan"]["complete"]


def test_ca_pkcs12_public_spki_matches_separate_key(agent, material, tmp_path):
    for name in ("ca.pfx", "ca.key"):
        write(tmp_path, name, (material / name).read_bytes())
    report = collect(agent, tmp_path)
    assert report["scan"]["complete"]
    container = record(report, "ca.pfx")
    key = record(report, "ca.key")
    assert container["kind"] == "container_private"
    assert container["private_key"] is True
    assert container["is_ca_key"] is True
    assert container["key_fingerprints"] == key["key_fingerprints"]
    assert key["is_ca_key"] is True


def test_multi_key_container_has_explicit_partial_coverage(agent, material, tmp_path, monkeypatch):
    write(tmp_path, "multiple.pfx", (material / "empty.pfx").read_bytes())
    original = agent.Collector.command

    def multiple(self, arguments, data):
        code, output, error = original(self, arguments, data)
        if arguments[0] == "pkcs12" and "-info" in arguments:
            error += b"\nKey bag\n"
        return code, output, error

    monkeypatch.setattr(agent.Collector, "command", multiple)
    report = collect(agent, tmp_path)
    item = record(report, "multiple.pfx")
    assert item["private_key"] is True
    assert item["key_fingerprints"]
    assert item["is_ca_key"] is None
    assert item["error"] == "multiple_private_keys_uninspected"
    assert not report["scan"]["complete"]


def test_malformed_outer_pem_never_masks_real_private_key(agent, material, tmp_path):
    opening = b"-----BEGIN CERTIFICATE-----\nbroken certificate\n"
    key = (material / "leaf.key").read_bytes()
    for name, data in (("unclosed.pem", opening + key),
                       ("nested.pem", opening + key + b"-----END CERTIFICATE-----\n")):
        write(tmp_path, name, data)
    report = collect(agent, tmp_path)
    for item in report["files"]:
        assert item["private_key"] is True
        assert item["encrypted"] is False
        assert item["key_fingerprints"]
        assert item["error"] == "malformed_pem"
    assert not report["scan"]["complete"]


def test_candidate_cap_keeps_private_after_public(agent, material):
    collector = agent.Collector({"roots": ["/synthetic"], "max_candidates": 1})
    public = collector.record("/synthetic/public.crt", False)
    public.update(collector.classify((material / "ca.crt").read_bytes(), ".crt"))
    collector.add_file(public)
    private = collector.record("/synthetic/private.key", False)
    private.update(collector.classify((material / "ca.key").read_bytes(), ".key"))
    with pytest.raises(agent.LimitReached, match="candidate_limit"):
        collector.add_file(private)
    assert len(collector.report["files"]) == 1
    assert collector.report["files"][0]["private_key"] is True
    assert collector.ca_fingerprints.intersection(private["key_fingerprints"])
    assert collector.report["scan"]["candidate_files"] == 2


@pytest.mark.parametrize("limit", ["read", "time"])
def test_private_prefix_retained_when_remaining_read_hits_limit(agent, material, tmp_path, monkeypatch, limit):
    write(tmp_path, "backup-without-extension", (material / "leaf.key").read_bytes() + b" " * 2048)
    overrides = {"content_scan_bytes": 1024}
    if limit == "read":
        overrides["max_read_bytes"] = 1024
    else:
        original = agent.Collector.budget

        def time_limit(self, code="runtime_limit"):
            if self.report["scan"]["total_read_bytes"] >= 1024:
                raise agent.LimitReached("runtime_limit")
            original(self, code)

        monkeypatch.setattr(agent.Collector, "budget", time_limit)
    report = collect(agent, tmp_path, **overrides)
    item = record(report, "backup-without-extension")
    assert item["private_key"] is True
    assert item["kind"] == "private_key"
    assert item["sha256"] is None
    assert item["error"] in ("read_bytes_limit", "runtime_limit")
    assert report["scan"]["limit_reached"]
    assert not report["scan"]["complete"]


@pytest.mark.parametrize("failure", ["unsupported", "timeout"])
def test_private_pkcs12_spki_failure_is_incomplete(agent, material, tmp_path, monkeypatch, failure):
    write(tmp_path, "uninspectable.pfx", (material / "ca.pfx").read_bytes())
    original = agent.Collector.command

    def unavailable(self, arguments, data):
        if arguments[0] == "pkey" and "P12" in arguments:
            if failure == "timeout":
                raise agent.ScanError("openssl_timeout")
            return 1, b"", b""
        return original(self, arguments, data)

    monkeypatch.setattr(agent.Collector, "command", unavailable)
    report = collect(agent, tmp_path)
    item = record(report, "uninspectable.pfx")
    assert item["kind"] == "container_private"
    assert item["private_key"] is True
    assert item["encrypted"] is False
    assert item["is_ca_key"] is None
    assert item["error"] in ("private_key_spki_unavailable", "openssl_timeout")
    assert not report["scan"]["complete"]


@pytest.mark.parametrize("named_group,exposed", [(0, False), (12346, True)])
def test_approved_acl_group_mask_is_not_owning_group_access(agent, monkeypatch, named_group, exposed):
    # mode 0640's group bits represent ACL_MASK, not the owning group's entry.
    entries = [(1, 6, 0xFFFFFFFF), (4, 0, 0xFFFFFFFF), (8, 4, named_group),
               (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)]
    raw = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    monkeypatch.setattr(agent.os, "getxattr", lambda *_args: raw)
    readable, writable, details = agent.acl_access(1, 0, 12345, 0o640, {0})
    assert readable is exposed
    assert writable is False
    assert "mode_broad_read" not in details


def test_group_mode_fallback_remains_when_access_acl_is_absent(agent, monkeypatch):
    def absent(*_args):
        raise OSError(errno.ENODATA, "synthetic no ACL")

    monkeypatch.setattr(agent.os, "getxattr", absent)
    readable, writable, details = agent.acl_access(1, 0, 12345, 0o640, {0})
    assert readable and not writable
    assert details == ["mode_broad_read"]


def test_invalid_acl_cannot_replace_mode_permissions_with_clean_result(agent, monkeypatch):
    raw = struct.pack("<I", 2) + struct.pack("<HHI", 16, 4, 0xFFFFFFFF)
    monkeypatch.setattr(agent.os, "getxattr", lambda *_args: raw)
    with pytest.raises(agent.ScanError, match="invalid_posix_acl"):
        agent.acl_access(1, 0, 12345, 0o640, {0})


def test_prime192v1_certificate_emits_real_bits_and_crypto_warning(agent, material, tmp_path, server):
    path = write(tmp_path, "weak-ec.crt", (material / "weak-ec.crt").read_bytes())
    report = collect(agent, tmp_path, known_used_files=[{"path": str(path), "purpose": "synthetic TLS service"}])
    assert report["scan"]["complete"]
    certificate = record(report, "weak-ec.crt")["certificates"][0]
    assert certificate["key_type"] == "EC"
    assert certificate["key_bits"] == 192
    validated = server._payload(json.loads(agent.encode_report(report)))
    findings = server._findings(validated, server._policy({}, time.time()), time.time())
    assert any(item["code"] == "weak_certificate_crypto" and item["state"] == 1 for item in findings)


def test_unresolved_ec_parameters_are_unknown_not_clean_zero_bits(agent, material, tmp_path, server):
    write(tmp_path, "unmapped-ec.crt", (material / "unmapped-ec.crt").read_bytes())
    report = collect(agent, tmp_path)
    assert not report["scan"]["complete"]
    assert record(report, "unmapped-ec.crt")["error"] == "ec_curve_unresolved"
    validated = server._payload(json.loads(agent.encode_report(report)))
    assert next(server.check_certificate_hygiene_scan({}, validated)).state == 3


@pytest.fixture(scope="module")
def protected_material(material, tmp_path_factory):
    """Generate format variants locally; no private fixture is committed."""
    directory = tmp_path_factory.mktemp("certificate-hygiene-protection")
    for form, suffix in (("DER", "der"), ("PEM", "pem")):
        for name, password in (("encrypted", "synthetic-test"), ("empty-password", "")):
            crypto("pkcs8", "-topk8", "-in", str(material / "leaf.key"),
                   "-outform", form, "-passout", "pass:" + password,
                   "-out", str(directory / (name + "." + suffix)))
    crypto("rsa", "-in", str(material / "leaf.key"), "-traditional", "-aes256",
           "-passout", "pass:synthetic-test", "-out", str(directory / "legacy.pem"))
    if Path("/usr/bin/ssh-keygen").exists():
        for name, password in (("ssh-protected", "synthetic-test"), ("ssh-plain", "")):
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", password,
                            "-f", str(directory / name)], check=True, capture_output=True, timeout=30)
        for cipher in ("aes128-gcm@openssh.com", "aes256-gcm@openssh.com", "chacha20-poly1305@openssh.com"):
            output = directory / ("ssh-" + cipher.split("@")[0])
            operation = subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519",
                                       "-N", "synthetic-test", "-Z", cipher, "-f", str(output)],
                                      check=False, capture_output=True, timeout=30)
            if operation.returncode and output.exists():
                output.unlink()
    return directory


def test_protection_envelopes_and_empty_password_keys(agent, protected_material, tmp_path):
    for name in ("encrypted.der", "encrypted.pem", "empty-password.der",
                 "empty-password.pem", "legacy.pem"):
        write(tmp_path, name, (protected_material / name).read_bytes())
    report = collect(agent, tmp_path)
    assert report["scan"]["complete"]
    for name in ("encrypted.der", "encrypted.pem", "legacy.pem"):
        item = record(report, name)
        assert item["kind"] == "encrypted_private_key" and item["encrypted"] is True
    for name in ("empty-password.der", "empty-password.pem"):
        item = record(report, name)
        assert item["kind"] == "private_key" and item["encrypted"] is False
        assert item["key_fingerprints"]


def test_openssh_protection_and_mixed_unknown_never_erase_plaintext(agent, material, protected_material, tmp_path):
    if not (protected_material / "ssh-plain").exists():
        pytest.skip("ssh-keygen unavailable for ephemeral OpenSSH fixture")
    for name in ("ssh-plain", "ssh-protected"):
        write(tmp_path, name, (protected_material / name).read_bytes())
    opening = b"-----BEGIN " + b"OPENSSH PRIVATE KEY" + b"-----\n"
    closing = b"-----END " + b"OPENSSH PRIVATE KEY" + b"-----\n"
    write(tmp_path, "mixed.pem", opening + b"broken\n" + closing
          + (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path)
    assert record(report, "ssh-plain")["encrypted"] is False
    assert record(report, "ssh-protected")["encrypted"] is True
    assert record(report, "mixed.pem")["encrypted"] is False
    assert record(report, "mixed.pem")["error"]


def test_forged_encrypted_label_and_truncated_der_remain_unknown(agent, protected_material, tmp_path):
    opening = b"-----BEGIN " + b"ENCRYPTED PRIVATE KEY" + b"-----\n"
    closing = b"-----END " + b"ENCRYPTED PRIVATE KEY" + b"-----\n"
    write(tmp_path, "forged.pem", opening + b"bm90IGEga2V5\n" + closing)
    write(tmp_path, "truncated.der", (protected_material / "encrypted.der").read_bytes()[:-10])
    report = collect(agent, tmp_path)
    assert record(report, "forged.pem")["private_key"] is True
    assert record(report, "forged.pem")["encrypted"] is None
    assert record(report, "truncated.der")["encrypted"] is None
    assert not report["scan"]["complete"]


def test_large_server_limits_are_reported_and_bounded(agent):
    config = {"max_seconds": 7200, "max_files": 10000000,
              "max_candidates": 5000, "max_read_bytes": 68719476736}
    collector = agent.Collector(config)
    assert collector.report["scan"]["limits"] == config
    for name, maximum in config.items():
        with pytest.raises(agent.ScanError):
            agent.validate_config({name: maximum + 1})
    for invalid in (1, "true", None):
        with pytest.raises(agent.ScanError):
            agent.validate_config({"use_index_hints": invalid})


def test_index_and_filesystem_overlap_and_union_paths(agent, material, tmp_path, monkeypatch):
    both = write(tmp_path, "both.pem", (material / "leaf.key").read_bytes())
    filesystem_only = write(tmp_path, "filesystem-only.crt", (material / "leaf.crt").read_bytes())
    started_walk = threading.Event()
    original = agent.Collector.scan_file

    def hinted(_timeout):
        assert started_walk.wait(2), "Index query should overlap filesystem work"
        return "plocate", "used", [str(both), str(both)]

    def observed(self, *args, **kwargs):
        started_walk.set()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(agent, "locate_hints", hinted)
    monkeypatch.setattr(agent.Collector, "scan_file", observed)
    report = collect(agent, tmp_path, use_index_hints=True)
    assert report["scan"]["complete"]
    assert len(report["files"]) == report["scan"]["candidate_files"] == 2
    assert record(report, both.name)["discovery_sources"] == ["filesystem", "index"]
    assert record(report, filesystem_only.name)["discovery_sources"] == ["filesystem"]
    assert report["scan"]["index"]["inspected"] == 1


def test_index_only_and_filesystem_only_are_independent(agent, material, tmp_path, monkeypatch):
    indexed = write(tmp_path, "index-only.key", (material / "leaf.key").read_bytes())
    ordinary = write(tmp_path, "ordinary.crt", (material / "leaf.crt").read_bytes())
    monkeypatch.setattr(agent, "locate_hints", lambda _timeout: ("locate", "used", [str(indexed)]))
    original = agent.Collector.scan_file

    def omit_from_walk(self, parent, name, path, *args):
        if self.discovery_source == "filesystem" and path == str(indexed):
            return
        return original(self, parent, name, path, *args)

    monkeypatch.setattr(agent.Collector, "scan_file", omit_from_walk)
    report = collect(agent, tmp_path, use_index_hints=True)
    assert record(report, indexed.name)["private_key"] is True
    assert record(report, indexed.name)["discovery_sources"] == ["index"]
    assert record(report, ordinary.name)["discovery_sources"] == ["filesystem"]
    assert len(report["files"]) == 2


def test_index_hints_cannot_expand_scope_follow_links_or_override_exclusions(agent, material, tmp_path, monkeypatch):
    scope = tmp_path / "scope"
    scope.mkdir()
    included = write(scope, "included.key", (material / "leaf.key").read_bytes())
    excluded = write(scope, "excluded.key", (material / "leaf.key").read_bytes())
    outside = write(tmp_path, "outside.key", (material / "leaf.key").read_bytes())
    link = scope / "link.key"
    link.symlink_to(outside)
    monkeypatch.setattr(agent, "locate_hints", lambda _timeout: (
        "plocate", "used", [str(included), str(excluded), str(outside), str(link),
                             str(scope / "missing.key")]))
    report = collect(agent, scope, use_index_hints=True, excluded_paths=[str(excluded)])
    assert report["scan"]["complete"]
    assert [item["path"] for item in report["files"]] == [str(included)]
    assert report["scan"]["index"]["inspected"] == 1


@pytest.mark.parametrize("status", ["unavailable", "failed"])
def test_index_failure_is_informational_when_walk_is_complete(agent, material, tmp_path, monkeypatch, status):
    write(tmp_path, "ordinary.key", (material / "leaf.key").read_bytes())
    monkeypatch.setattr(agent, "locate_hints", lambda _timeout: ("none", status, []))
    report = collect(agent, tmp_path, use_index_hints=True)
    assert report["scan"]["complete"]
    assert report["scan"]["index"]["status"] == status
    assert record(report, "ordinary.key")["discovery_sources"] == ["filesystem"]


def test_path_changes_merge_provenance_and_keep_stronger_private_evidence(agent, material, tmp_path):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "changed.pem")
    first = collector.record(path, False)
    first.update(collector.classify((material / "leaf.key").read_bytes(), ".pem"))
    first.update(discovery_sources=["index"], sha256="a" * 64)
    collector.add_file(first)
    second = collector.record(path, False)
    second.update(collector.classify((material / "leaf.crt").read_bytes(), ".pem"))
    second.update(discovery_sources=["filesystem"], sha256="b" * 64)
    collector.add_file(second)
    assert len(collector.report["files"]) == collector.report["scan"]["candidate_files"] == 1
    retained = collector.report["files"][0]
    assert retained["private_key"] is True
    assert retained["sha256"] is None
    assert retained["error"] == "file_changed_between_sources"
    assert retained["discovery_sources"] == ["filesystem", "index"]
    assert collector.report["scan"]["error_count"] == 1


def test_same_key_in_different_paths_is_not_deduplicated(agent, material, tmp_path, monkeypatch):
    paths = [write(tmp_path, name, (material / "leaf.key").read_bytes())
             for name in ("one.key", "two.key")]
    monkeypatch.setattr(agent, "locate_hints", lambda _timeout: ("plocate", "used", [str(p) for p in paths]))
    report = collect(agent, tmp_path, use_index_hints=True)
    assert len(report["files"]) == 2
    assert report["files"][0]["key_fingerprints"] == report["files"][1]["key_fingerprints"]
    assert all(item["discovery_sources"] == ["filesystem", "index"] for item in report["files"])


def test_index_private_finding_survives_full_walk_read_budget(agent, material, tmp_path, monkeypatch):
    indexed = write(tmp_path, "priority.key", (material / "leaf.key").read_bytes())
    write(tmp_path, "large-data.bin", b"x" * 131072)

    def ready_index(self):
        self.index_future = agent.concurrent.futures.Future()
        self.index_future.set_result(("plocate", "used", [str(indexed)]))

    monkeypatch.setattr(agent.Collector, "start_index", ready_index)
    report = collect(agent, tmp_path, use_index_hints=True,
                     max_read_bytes=max(1024, indexed.stat().st_size * 2))
    item = record(report, indexed.name)
    assert item["private_key"] is True and item["encrypted"] is False
    assert "index" in item["discovery_sources"]
    assert report["scan"]["limit_reached"]
    assert not report["scan"]["complete"]


def test_index_reports_completed_query_even_if_walk_exhausted_budget(agent, material, tmp_path, monkeypatch):
    first_read = threading.Event()
    indexed = write(tmp_path, "second.key", (material / "leaf.key").read_bytes())
    write(tmp_path, "first.bin", b"x" * 131072)
    original = agent.Collector.scan_file

    def delayed_query(_timeout):
        assert first_read.wait(2)
        return "plocate", "used", [str(indexed)]

    def noticed(self, *args, **kwargs):
        first_read.set()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(agent, "locate_hints", delayed_query)
    monkeypatch.setattr(agent.Collector, "scan_file", noticed)
    report = collect(agent, tmp_path, use_index_hints=True, max_read_bytes=1024)
    assert not report["scan"]["complete"]
    assert report["scan"]["index"]["status"] == "used"
    assert report["scan"]["index"]["candidates"] == 1
    assert report["scan"]["index"]["inspected"] <= 1


def test_index_hint_ancestor_permissions_are_assessed(agent, material, tmp_path, monkeypatch):
    writable = tmp_path / "writable"
    writable.mkdir()
    writable.chmod(0o777)
    indexed = write(writable, "index-only.key", (material / "leaf.key").read_bytes())
    monkeypatch.setattr(agent, "locate_hints", lambda _timeout: ("plocate", "used", [str(indexed)]))
    original = agent.Collector.scan_file

    def omit_from_walk(self, parent, name, path, *args):
        if self.discovery_source == "filesystem":
            return
        return original(self, parent, name, path, *args)

    monkeypatch.setattr(agent.Collector, "scan_file", omit_from_walk)
    report = collect(agent, tmp_path, use_index_hints=True)
    item = record(report, indexed.name)
    assert item["writable"] and item["permissions"] == "exposed"
    assert "writable_parent_path" in item["permission_details"]


def test_untrusted_index_program_is_never_executed(agent, tmp_path, monkeypatch):
    fake = write(tmp_path, "locate", b"not executable", mode=0o777)
    monkeypatch.setattr(agent.os.path, "realpath", lambda _path: str(fake))

    def unexpected(*_args, **_kwargs):
        pytest.fail("Unsafe index executable must not be launched")

    monkeypatch.setattr(agent.subprocess, "Popen", unexpected)
    assert agent.locate_hints(1) == ("none", "unavailable", [])



@pytest.fixture
def trusted_index_probe(agent, tmp_path, monkeypatch):
    """Isolate query transport tests from runner-owned executable directories.

    This controlled trust boundary is only for process/output tests. The separate
    untrusted-program regression continues to exercise the real safety checks.
    """
    probe = write(tmp_path, "synthetic-locate", b"fixture placeholder", mode=0o700)
    identity = probe.stat()
    original_fstat = agent.os.fstat

    def isolated_directory(path, protected=False):
        assert path == str(tmp_path) and protected is True
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def controlled_owner(descriptor):
        result = original_fstat(descriptor)
        if (result.st_dev, result.st_ino) == (identity.st_dev, identity.st_ino):
            return SimpleNamespace(st_mode=result.st_mode, st_uid=0)
        return result

    monkeypatch.setattr(agent.os.path, "realpath", lambda _path: str(probe))
    monkeypatch.setattr(agent, "open_directory", isolated_directory)
    monkeypatch.setattr(agent.os, "fstat", controlled_owner)
    return probe


def test_index_query_has_fixed_arguments_nul_paths_and_no_inherited_database(agent, tmp_path, monkeypatch, trusted_index_probe):
    expected = str(tmp_path / "one.key")
    original_popen = subprocess.Popen
    seen = []
    monkeypatch.setenv("LOCATE_PATH", "/untrusted/database")

    def fixed_fixture(arguments, **kwargs):
        seen.append((arguments, kwargs))
        fixture = "import os; os.write(1, " + repr(os.fsencode(expected) + b"\x00" + os.fsencode(expected) + b"\x00") + ")"
        return original_popen([sys.executable, "-c", fixture], **kwargs)

    monkeypatch.setattr(agent.subprocess, "Popen", fixed_fixture)
    assert agent.locate_hints(1) == ("plocate", "used", [expected])
    arguments, options = seen[0]
    assert arguments[1:6] == ["--null", "--ignore-case", "--limit", "2048", "--regex"]
    assert "LOCATE_PATH" not in options["env"]
    assert options.get("shell", False) is False


def test_index_query_timeout_kills_and_reaps_only_its_child(agent, monkeypatch, trusted_index_probe):
    original_popen = subprocess.Popen
    children = []

    def blocked_fixture(_arguments, **kwargs):
        child = original_popen([sys.executable, "-c", "import time; time.sleep(2)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(agent.subprocess, "Popen", blocked_fixture)
    assert agent.locate_hints(0.05) == ("plocate", "failed", [])
    assert len(children) == 1 and children[0].poll() is not None


def test_invalid_kdf_parameters_are_not_evidence_of_encryption(agent, protected_material):
    data = (protected_material / "encrypted.der").read_bytes()
    assert agent.encrypted_der_key(data)
    iteration = b"\x02\x02\x08\x00"
    assert iteration in data
    invalid = data.replace(iteration, b"\x02\x02\x00\x00", 1)
    assert not agent.encrypted_der_key(invalid)


def _observed_record(agent, collector, path, data, source, digest, permissions="restricted", writable=False):
    """Produce realistic independent-source observations for merge regressions."""
    item = collector.record(path, writable)
    item.update(collector.classify(data, ".pem"))
    item.update(discovery_sources=[source], sha256=digest, permissions=permissions, writable=writable)
    return item


def test_merge_keeps_plaintext_accessibility_and_encrypted_snapshot_exposure(agent, material, tmp_path, server):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "changed.pem")
    old = _observed_record(agent, collector, path, (material / "leaf.key").read_bytes(), "index", "a" * 64)
    new = _observed_record(agent, collector, path, (material / "encrypted.pem").read_bytes(),
                           "filesystem", "b" * 64, permissions="exposed", writable=True)
    collector.add_file(old)
    collector.add_file(new)
    merged = collector.report["files"][0]
    assert merged["private_key"] is True and merged["encrypted"] is False
    assert merged["permissions"] == "exposed" and merged["writable"]
    assert merged["sha256"] is None and merged["error"]
    findings = server._findings({"platform": "linux", "files": [server._file(merged)]}, server._policy({}, time.time()), time.time())
    critical = {item["code"] for item in findings if item["state"] == 2}
    assert {"unassigned_private_key", "key_exposure", "file_replaceable"} <= critical


def test_merge_keeps_exposure_when_later_permissions_are_restricted(agent, material, tmp_path):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "permissions.key")
    data = (material / "leaf.key").read_bytes()
    collector.add_file(_observed_record(agent, collector, path, data, "index", "a" * 64, "exposed"))
    collector.add_file(_observed_record(agent, collector, path, data, "filesystem", "a" * 64))
    merged = collector.report["files"][0]
    assert merged["permissions"] == "exposed"
    assert merged["sha256"] is None and merged["error"] == "file_changed_between_sources"


def test_failed_second_read_invalidates_approval_but_preserves_private_evidence(agent, material, tmp_path, server):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "unreadable.key")
    collector.add_file(_observed_record(agent, collector, path, (material / "leaf.key").read_bytes(),
                                        "index", "a" * 64, permissions="exposed"))
    failed = collector.record(path, False)
    failed.update(error="file_unreadable", discovery_sources=["filesystem"])
    collector.add_file(failed)
    merged = collector.report["files"][0]
    assert merged["private_key"] is True and merged["encrypted"] is False
    assert merged["permissions"] == "exposed"
    assert merged["sha256"] is None and merged["error"]
    assert merged["discovery_sources"] == ["filesystem", "index"]
    server._file(merged)


def test_merge_retains_separate_ca_certificate_and_private_key_association(agent, material, tmp_path, server):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "ca-material.pem")
    collector.add_file(_observed_record(agent, collector, path, (material / "ca.key").read_bytes(),
                                        "index", "a" * 64))
    collector.add_file(_observed_record(agent, collector, path, (material / "ca.crt").read_bytes(),
                                        "filesystem", "b" * 64))
    merged = collector.report["files"][0]
    assert merged["private_key"] is True and merged["is_ca_key"] is True
    assert merged["certificates"][0]["key_fingerprint"] in merged["key_fingerprints"]
    assert merged["sha256"] is None
    findings = server._findings({"platform": "linux", "files": [server._file(merged)]}, server._policy({}, time.time()), time.time())
    assert any(item["code"] == "ca_private_key" and item["state"] == 2 for item in findings)


def _finding_approval(path="/srv/example/server.key", **overrides):
    """Build non-secret approval metadata with explicit finding-level scope."""
    entry = {"path": path, "sha256": "a" * 64, "owner": "Operations",
             "reason": "Documented test acceptance", "expires": "2028-02-29",
             "finding_codes": ["unassigned_private_key"]}
    entry.update(overrides)
    return entry


def test_scoped_approval_is_transported_without_filtering_evidence(agent, material, tmp_path):
    data = (material / "leaf.key").read_bytes()
    path = write(tmp_path, "reviewed.key", data, mode=0o644)
    approval = _finding_approval(str(path), sha256=agent.hashlib.sha256(data).hexdigest().upper(),
                                 expires="2000-01-01",
                                 finding_codes=["unassigned_private_key", "key_exposure"])
    baseline = collect(agent, tmp_path)
    report = collect(agent, tmp_path, approved_files=[approval])
    assert report["files"] == baseline["files"]
    assert report["files"][0]["private_key"] is True
    assert report["files"][0]["permissions"] == "exposed"
    transported = report["approved_files"][0]
    assert transported["sha256"] == approval["sha256"].lower()
    assert transported["expires"] == "2000-01-01"
    assert transported["finding_codes"] == ["key_exposure", "unassigned_private_key"]
    assert json.loads(agent.encode_report(report))["approved_files"] == report["approved_files"]


@pytest.mark.parametrize("override", [
    {"path": "relative.key"}, {"path": "/srv/*.key"}, {"path": "/srv/x?.key"},
    {"path": "/srv/[x].key"}, {"path": "/srv/../server.key"}, {"path": "/"},
    {"path": "/srv/key/"}, {"path": "/srv//key"}, {"path": "/srv/./key"},
    {"sha256": "a" * 63}, {"sha256": "g" * 64}, {"sha256": 123},
    {"owner": " "}, {"owner": "x\nowner"}, {"owner": "x" * 513},
    {"reason": ""}, {"reason": None}, {"reason": "reason\x7f"},
    {"expires": "2027-02-29"}, {"expires": "2028-2-29"}, {"expires": "0000-01-01"},
    {"expires": "2028-01-01T00:00:00Z"}, {"finding_codes": []},
    {"finding_codes": "key_exposure"}, {"finding_codes": ["key_exposure", "key_exposure"]},
    {"finding_codes": ["scan_incomplete"]}, {"finding_codes": [1]},
    {"finding_codes": [{}]}, {"allow_ca_key": True}, {"unexpected": False},
])
def test_invalid_finding_approvals_fail_configuration(agent, override):
    with pytest.raises(agent.ScanError):
        agent.validate_config({"approved_files": [_finding_approval(**override)]})


@pytest.mark.parametrize("field", ["path", "sha256", "owner", "reason", "expires", "finding_codes"])
def test_finding_approval_requires_all_explicit_fields(agent, field):
    entry = _finding_approval()
    entry.pop(field)
    with pytest.raises(agent.ScanError):
        agent.validate_config({"approved_files": [entry]})


def test_duplicate_normalized_approval_hash_rejected_but_separate_copies_allowed(agent):
    first = _finding_approval()
    duplicate = _finding_approval(sha256="A" * 64)
    with pytest.raises(agent.ScanError, match="duplicate_file_approval"):
        agent.validate_config({"approved_files": [first, duplicate]})
    second = _finding_approval(path="/srv/example/copy.key")
    assert len(agent.validate_config({"approved_files": [first, second]})["approved_files"]) == 2


def test_approval_counts_and_total_configuration_remain_bounded(agent):
    with pytest.raises(agent.ScanError, match="invalid_approved_files"):
        agent.validate_config({"approved_files": [_finding_approval()] * 1001})
    entries = [_finding_approval(path="/srv/example/key-" + str(index), reason="x" * 512)
               for index in range(100)]
    with pytest.raises(agent.ScanError, match="config_too_large"):
        agent.validate_config({"approved_files": entries})


def test_report_bound_discards_approvals_before_private_file_evidence(agent, material, tmp_path, monkeypatch):
    path = write(tmp_path, "retained.key", (material / "leaf.key").read_bytes())
    report = collect(agent, tmp_path, approved_files=[_finding_approval(str(path), reason="x" * 512)])
    without = dict(report, approved_files=[])
    bound = len(json.dumps(without, ensure_ascii=True, separators=(",", ":")).encode("ascii")) + 200
    assert len(json.dumps(report, ensure_ascii=True, separators=(",", ":")).encode("ascii")) > bound
    monkeypatch.setattr(agent, "MAX_REPORT", bound)
    encoded = agent.encode_report(report)
    result = json.loads(encoded)
    assert len(encoded.encode("ascii")) <= bound
    assert result["approved_files"] == []
    assert len(result["files"]) == 1 and result["files"][0]["private_key"] is True
    assert result["scan"]["complete"] is False and result["scan"]["limit_reached"]
    assert result["scan"]["errors"][0]["code"] == "report_size_limit"


@pytest.mark.parametrize("cipher", ["aes128-gcm", "aes256-gcm", "chacha20-poly1305"])
def test_openssh_authenticated_cipher_tags_are_validated(agent, protected_material, tmp_path, cipher):
    fixture = protected_material / ("ssh-" + cipher)
    if not fixture.exists():
        pytest.skip("Local ssh-keygen does not support requested authenticated cipher")
    material = fixture.read_bytes()
    payload = agent.pem_payload(material, "OPENSSH PRIVATE KEY")
    assert agent.openssh_key_encryption(payload) is True
    assert agent.openssh_key_encryption(payload[:-1]) is None
    assert agent.openssh_key_encryption(payload[:-16]) is None
    assert agent.openssh_key_encryption(payload + b"x") is None
    write(tmp_path, "authenticated.key", material)
    report = collect(agent, tmp_path)
    item = record(report, "authenticated.key")
    assert item["kind"] == "encrypted_private_key" and item["encrypted"] is True
    assert item["error"] is None


def test_plain_openssh_payload_rejects_an_unexpected_authentication_tag(agent, protected_material):
    fixture = protected_material / "ssh-plain"
    if not fixture.exists():
        pytest.skip("ssh-keygen unavailable")
    payload = agent.pem_payload(fixture.read_bytes(), "OPENSSH PRIVATE KEY")
    assert agent.openssh_key_encryption(payload) is False
    assert agent.openssh_key_encryption(payload + b"x" * 16) is None


@pytest.mark.parametrize("code", ["der_element_bound", "certificate_limit", "openssl_output_bound", "openssl_timeout"])
def test_certificate_metadata_limits_remain_explicit_coverage_errors(agent, monkeypatch, code):
    collector = agent.Collector({})
    monkeypatch.setattr(collector, "command", lambda _arguments, _data: (0, b"synthetic-public-metadata", b""))

    def bounded(_data):
        raise agent.ScanError(code)

    monkeypatch.setattr(agent, "certificate_metadata", bounded)
    with pytest.raises(agent.ScanError, match=code):
        collector.certificate(b"synthetic-public-input", "DER")


def test_normal_invalid_certificate_format_is_still_nonmatching(agent, monkeypatch):
    collector = agent.Collector({})
    monkeypatch.setattr(collector, "command", lambda _arguments, _data: (0, b"synthetic-public-metadata", b""))

    def invalid(_data):
        raise agent.ScanError("invalid_der")

    monkeypatch.setattr(agent, "certificate_metadata", invalid)
    assert collector.certificate(b"synthetic-public-input", "DER") is None


def test_merge_unknown_container_and_encrypted_key_keeps_valid_unknown_protection(agent, material, tmp_path, server):
    collector = agent.Collector({"roots": [str(tmp_path)]})
    path = str(tmp_path / "changed-container.p12")
    unknown = collector.record(path, False)
    unknown.update(kind="container_unknown", error="protected_or_invalid", sha256="a" * 64,
                   discovery_sources=["index"], permissions="restricted")
    encrypted = _observed_record(agent, collector, path, (material / "encrypted.pem").read_bytes(),
                                 "filesystem", "b" * 64)
    collector.add_file(unknown)
    collector.add_file(encrypted)
    merged = collector.report["files"][0]
    assert merged["kind"] == "private_key" and merged["private_key"] is True
    assert merged["encrypted"] is None and merged["sha256"] is None
    assert merged["error"] == "file_changed_between_sources"
    assert merged["discovery_sources"] == ["filesystem", "index"]
    server._file(merged)
