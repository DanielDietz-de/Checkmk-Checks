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
        agent.validate_config({"max_candidates": 1001})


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
