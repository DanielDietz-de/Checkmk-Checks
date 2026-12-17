"""Security contract and portable runtime coverage for the native Windows collector.

The actual Windows PowerShell 5.1 ACL, reparse and Win32 handle tests live in
Test-CertificateHygiene.ps1 and run in the dedicated Windows workflow.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
COLLECTOR = PACKAGE / "src/agents/windows/plugins/mk_certificate_hygiene.ps1"
NATIVE_TEST = PACKAGE / "tests/Test-CertificateHygiene.ps1"
CONFIG = PACKAGE / "src/agents/config/certificate_hygiene.windows.json"
WORKFLOW = ROOT / ".github/workflows/certificate-hygiene-windows-ci.yml"


def test_windows_defaults_are_bounded_and_do_not_grant_broad_trust():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    assert config["roots"] is None
    assert config["excluded_paths"] == []
    assert config["known_used_files"] == []
    assert config["approved_files"] == []
    assert config["use_index_hints"] is False
    assert set(config["trusted_sids"]) == {"S-1-5-18", "S-1-5-32-544", "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
    assert 0 < config["max_seconds"] <= 300
    assert 0 < config["max_files"] <= 500_000
    assert 0 < config["max_candidates"] <= 1000
    assert 0 < config["content_scan_bytes"] <= 65536
    assert config["content_scan_bytes"] <= config["max_file_size"] <= 2 * 1024**2
    assert 0 < config["max_read_bytes"] <= 1024**3


def test_private_container_import_is_ephemeral_and_never_falls_back():
    source = COLLECTOR.read_text(encoding="utf-8")
    imports = re.findall(r"^\s*\$collection\.Import\((.*)\)", source, re.MULTILINE)
    assert imports == ["$Bytes"]
    assert "LoadPkcs12Collection($Bytes,[string]::Empty," in source
    assert "X509KeyStorageFlags]::EphemeralKeySet,$limits)" in source
    assert "$limits.TotalKdfIterationLimit=300000" in source
    assert "pfx_bounded_import_unavailable" in source
    assert "$Bytes" in imports
    assert "X509ContentType]::Pkcs7" in source
    for flag in ("PersistKeySet", "UserKeySet", "MachineKeySet", "DefaultKeySet"):
        assert flag not in source
    for unsafe in ("ExportParameters", "ExportPkcs", "Export(", "X509Chain", "Download", "Invoke-WebRequest"):
        assert unsafe not in source
    assert "container_protected_or_invalid" in source


def test_file_access_holds_a_nofollow_readonly_handle_and_reports_limits():
    source = COLLECTOR.read_text(encoding="utf-8")
    assert "NtCreateFile(out handle, 0x00120089u," in source
    assert "IntPtr.Zero, 0, 1, 1, options" in source
    assert "attributes.Attributes = 0x40 | 0x1000" in source
    assert "ReadSecurity($Handle)" in source
    assert "Get-Acl" not in source
    assert "GetFinalPathNameByHandleW" in source
    assert "remote_target_rejected" in source
    assert "path_changed_or_reparse_parent" in source
    for coverage_error in (
        "read_budget",
        "scan_limit",
        "reparse_entry_skipped",
        "fixed_volume_without_drive_letter",
        "certificate_store_unavailable",
        "acl_unavailable",
        "report_size_limit",
        "certificate_metadata_limit",
    ):
        assert coverage_error in source
    assert "$Report.scan.errors.Count -lt 100" in source
    assert "4194304" in source


def test_windows_entrypoint_and_wire_format_are_safe():
    source = COLLECTOR.read_text(encoding="utf-8")
    assert "#requires -Version 5.1" in source
    assert "if ($MyInvocation.InvocationName -ne '.')" in source
    assert "<<<certificate_hygiene:sep(0)>>>" in source
    assert "ConvertTo-Json -InputObject $Value -Depth 20 -Compress" in source
    assert r"[^\x20-\x7e]" in source
    assert "configuration_or_runtime_failed" in source
    assert re.search(r"\bexit 0\b", source)
    assert "Cert:\\LocalMachine" in source
    assert "Cert:\\CurrentUser" not in source


def test_native_workflow_pins_dependencies_and_executes_behavior():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "runs-on: windows-2025" in workflow
    assert "shell: powershell" in workflow
    assert "Test-CertificateHygiene.ps1" in workflow
    assert "-Portable" not in workflow
    assert "PSScriptAnalyzer -RequiredVersion 1.25.0" in workflow
    assert "persist-credentials: false" in workflow
    actions = re.findall(r"uses:\s+\S+@(\S+)", workflow)
    assert actions and all(re.fullmatch(r"[a-f0-9]{40}", ref) for ref in actions)


def test_no_static_private_key_fixture_is_tracked():
    header = re.compile(r"-{5}BEGIN (?:(?:RSA|EC|DSA|ENCRYPTED|OPENSSH) )?PRIVATE KEY-{5}")
    for path in (COLLECTOR, NATIVE_TEST):
        assert not header.search(path.read_text(encoding="utf-8")), path
    native = NATIVE_TEST.read_text(encoding="utf-8")
    assert "[Security.Cryptography.RSA]::Create()" in native
    assert "CreateSelfSigned" in native


def test_portable_parser_and_real_certificate_behavior_when_runtime_available():
    runtime = os.environ.get("CHECKMK_TEST_PWSH") or shutil.which("pwsh")
    if not runtime:
        pytest.skip("PowerShell unavailable; Windows 5.1 behavior is a dedicated CI gate")
    result = subprocess.run(
        [runtime, "-NoLogo", "-NoProfile", "-File", str(NATIVE_TEST), "-Portable"],
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode=portable parsing/protocol" in result.stdout


def test_windows_launcher_uses_fixed_binary_and_reports_missing_runtime():
    launcher = (PACKAGE / "src/agents/windows/plugins/mk_certificate_hygiene.cmd").read_text(encoding="utf-8")
    assert "ProgramW6432" in launcher and "ProgramFiles" in launcher
    assert "DisableDelayedExpansion" in launcher
    assert "-NoLogo -NoProfile -NonInteractive -File" in launcher
    assert "ExecutionPolicy" not in launcher
    assert r"%ProgramData%\checkmk\agent\bin\mk_certificate_hygiene.ps1" in launcher
    assert r'-ConfigPath "%ProgramData%\checkmk\agent\config\certificate_hygiene.windows.json"' in launcher
    assert "exit /b %ERRORLEVEL%" in launcher
    error_line = next(line[5:] for line in launcher.splitlines() if line.startswith("echo {"))
    report = json.loads(error_line.replace("%CERT_HYGIENE_ERROR%", "pwsh7_unavailable"))
    assert report["scan"]["complete"] is False
    assert report["scan"]["errors"][0]["code"] == "pwsh7_unavailable"
    assert report["files"] == []
    assert 'set "CERT_HYGIENE_ERROR=collector_script_unavailable"' in launcher
    assert 'if not exist "%CERT_HYGIENE_SCRIPT%" goto :script_missing' in launcher


def test_optional_index_adapter_has_fixed_local_query_and_timeouts():
    source = COLLECTOR.read_text(encoding="utf-8")
    assert "$connection.Mode=1" in source
    assert "$connection.ConnectionTimeout=5" in source
    assert "$connection.CommandTimeout=5" in source
    assert "SELECT TOP 2048 System.ItemPathDisplay FROM SystemIndex WHERE SCOPE='file:'" in source
    assert "$examined -lt 2048" in source
    assert "Test-HygieneHintScope $hint $roots $Configuration.excluded_paths" in source
    assert "file_changed_between_sources" in source
    assert "discovery_sources" in source
    for mutation in ("Start-Service", "Set-Service", "Search.Manager", "Reindex", "ResetIndex"):
        assert mutation not in source
