#!/usr/bin/env python3
"""Exercise the installed collectors and native Checkmk APIs in clean CI sites.

Run as the site user after MKP installation. The temporary certificate/key pair
is generated at runtime, never printed, never imported into a trust store and
deleted with its temporary directory. No production service or network is used.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SITE = Path(os.environ["OMD_ROOT"])
COLLECTOR = SITE / "local/share/check_mk/agents/plugins/mk_certificate_hygiene"
# OMD exports site-specific library paths. The system OpenSSL binary must use
# system libraries, just as the installed collector does for every invocation.
OPENSSL_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C",
               "OPENSSL_CONF": "/dev/null"}
sys.path.insert(0, str(SITE / "local/lib/python3"))

from cmk.agent_based.v2 import Result, Service, State
from cmk.rulesets.v1.form_specs import Dictionary

from bakery_site_runtime import BakerySiteRuntimeTests

check = importlib.import_module("cmk_addons.plugins.certificate_hygiene.agent_based.certificate_hygiene")
rules = importlib.import_module("cmk_addons.plugins.certificate_hygiene.rulesets.certificate_hygiene")


def collect(configuration: Path) -> dict:
    """Parse only the installed executable's bounded metadata section."""
    completed = subprocess.run(
        [sys.executable, str(COLLECTOR), "--config", str(configuration)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    lines = completed.stdout.splitlines()
    if len(lines) != 2 or lines[0] != "<<<certificate_hygiene:sep(0)>>>":
        raise AssertionError("Installed collector did not produce the expected section")
    parsed = check.parse_certificate_hygiene([[lines[1]]])
    if "error" in parsed:
        raise AssertionError("Installed collector metadata was rejected by the installed parser")
    return parsed


def state_of(function, section) -> State:
    """Require native Checkmk Result objects, with no API replacement."""
    results = [item for item in function({}, section) if isinstance(item, Result)]
    if len(results) != 1:
        raise AssertionError("Expected one aggregate service result")
    return results[0].state


class SiteRuntimeTests(unittest.TestCase):
    """Cover native registration and executable-to-parser-to-check behavior."""

    def test_native_registration_and_rules(self):
        self.assertTrue(COLLECTOR.is_file())
        self.assertIsInstance(rules._form(), Dictionary)
        self.assertEqual(rules.rule_spec_certificate_hygiene.name, "certificate_hygiene")
        self.assertEqual(check.check_plugin_certificate_hygiene_scan.service_name, "Certificate file scan")
        services = list(check.discover_certificate_hygiene({"error": "failed"}))
        self.assertEqual(len(services), 1)
        self.assertIsInstance(services[0], Service)

    @unittest.skipUnless(os.environ.get("CERTIFICATE_HYGIENE_DISCOVERY_CI") == "1",
                         "Temporary Checkmk host creation is restricted to isolated CI sites")
    def test_actual_service_discovery_for_empty_and_failed_sections(self):
        """Use the real discovery engine and cached data without network access."""
        with tempfile.TemporaryDirectory(prefix="certificate-discovery-") as directory:
            hostname = Path(directory).name
            configuration = SITE / "etc/check_mk/conf.d" / (hostname + ".mk")
            cached = SITE / "tmp/check_mk/cache" / hostname
            autochecks = SITE / "var/check_mk/autochecks" / (hostname + ".mk")
            for path in (configuration, cached, autochecks):
                self.assertFalse(path.exists(), "Fixture must not replace an existing host")
            configuration.parent.mkdir(parents=True, exist_ok=True)
            cached.parent.mkdir(parents=True, exist_ok=True)
            try:
                with configuration.open("x", encoding="utf-8") as handle:
                    handle.write("all_hosts += [" + repr(hostname) + "]\n")
                    handle.write("ipaddresses.update({" + repr(hostname) + ": '127.0.0.1'})\n")
                    # Bare legacy all_hosts entries do not imply the TCP aux tag.
                    # Both supported versions require tcp=tcp to build an agent source.
                    tags = {
                        "agent": "cmk-agent", "tcp": "tcp", "checkmk-agent": "checkmk-agent",
                        "snmp_ds": "no-snmp", "piggyback": "no-piggyback",
                        "address_family": "ip-v4-only", "site": SITE.name,
                    }
                    handle.write("host_tags.update(" + repr({hostname: tags}) + ")\n")
                empty = {
                    "schema_version": 1, "collector_version": "1.1.0", "platform": "linux",
                    "observed_at": time.time(), "files": [],
                    "scan": {"complete": True, "roots": ["/example"], "excluded_paths": [],
                             "scanned_files": 0, "candidate_files": 0, "error_count": 0,
                             "skipped_files": 0, "duration_seconds": 0, "errors": [],
                             "limit_reached": False, "content_scan_bytes": 65536,
                             "max_file_size": 2097152, "total_read_bytes": 0},
                }
                for body in (json.dumps(empty), "{invalid-json"):
                    with self.subTest(payload="valid empty" if body.startswith('{"') else "failed"):
                        autochecks.unlink(missing_ok=True)
                        cached.write_text("<<<check_mk>>>\nAgentOS: linux\n"
                                          "<<<certificate_hygiene:sep(0)>>>\n" + body + "\n",
                                          encoding="utf-8")
                        # Exercise the documented operator discovery mode. Debug mode
                        # additionally validates unrelated legacy SNMP trees from all
                        # repository packages before the selected checks can run.
                        try:
                            completed = subprocess.run(
                                [str(SITE / "bin/cmk"), "-v", "--cache", "--no-tcp", "-I",
                                 "--detect-plugins=certificate_hygiene_scan,certificate_hygiene_findings", hostname],
                                capture_output=True, text=True, timeout=90, check=False,
                            )
                        except subprocess.TimeoutExpired as exc:
                            self.fail("Discovery timed out; stdout=%r stderr=%r" % (exc.stdout, exc.stderr))
                        diagnostic = "Discovery stdout:\n" + completed.stdout + "\nDiscovery stderr:\n" + completed.stderr
                        self.assertEqual(completed.returncode, 0, diagnostic)
                        try:
                            discovered = ast.literal_eval(autochecks.read_text(encoding="utf-8"))
                        except (OSError, SyntaxError, ValueError) as exc:
                            self.fail("Cannot read discovery result (%s).\n%s" % (type(exc).__name__, diagnostic))
                        self.assertIsInstance(discovered, list, diagnostic)
                        self.assertTrue(all(isinstance(item, dict) for item in discovered), diagnostic)
                        self.assertEqual(
                            {item.get("check_plugin_name") for item in discovered},
                            {"certificate_hygiene_scan", "certificate_hygiene_findings"}, diagnostic,
                        )
                        self.assertEqual(len(discovered), 2, diagnostic)
                        self.assertTrue(all("item" in item and item["item"] is None for item in discovered), diagnostic)
            finally:
                for path in (configuration, cached, autochecks):
                    path.unlink(missing_ok=True)

    def test_generated_real_files_and_stale_critical(self):
        with tempfile.TemporaryDirectory(prefix="certificate-hygiene-site-") as directory:
            base = Path(directory)
            base.chmod(0o700)
            scope = base / "scope"
            scope.mkdir(mode=0o700)
            key, cert, container = scope / "orphan.key", scope / "leaf.crt", scope / "export.pfx"
            subprocess.run(
                ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", str(key), "-out", str(cert), "-days", "2",
                 "-subj", "/CN=certificate-hygiene.invalid",
                 "-addext", "basicConstraints=critical,CA:FALSE"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                env=OPENSSL_ENV,
            )
            subprocess.run(
                ["/usr/bin/openssl", "pkcs12", "-export", "-inkey", str(key),
                 "-in", str(cert), "-out", str(container), "-passout", "pass:"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                env=OPENSSL_ENV,
            )
            for path in (key, cert, container):
                path.chmod(0o600)
            configuration = base / "config.json"
            configuration.write_text(json.dumps({
                "roots": [str(scope)], "excluded_paths": [], "max_seconds": 20,
            }), encoding="utf-8")
            configuration.chmod(0o600)
            section = collect(configuration)
            by_name = {Path(item["path"]).name: item for item in section["files"]}
            self.assertEqual(by_name["orphan.key"]["kind"], "private_key")
            self.assertEqual(by_name["leaf.crt"]["kind"], "public_certificate")
            self.assertEqual(by_name["export.pfx"]["kind"], "container_private")
            self.assertFalse(by_name["export.pfx"]["encrypted"])
            self.assertFalse(by_name["orphan.key"]["is_ca_key"])
            self.assertEqual(state_of(check.check_certificate_hygiene_scan, section), State.OK)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, section), State.CRIT)
            # Transport protected-config acceptances through the actual executable,
            # parser and native Checkmk Result API; never delete private records.
            config = json.loads(configuration.read_text(encoding="utf-8"))
            config["approved_files"] = [{
                "path": item["path"], "sha256": item["sha256"],
                "owner": "CI service team", "reason": "Temporary generated validation material",
                "expires": time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 86400)),
                "finding_codes": [
                    "unassigned_private_key" if item["kind"] == "private_key" else "unapproved_key_container",
                    "duplicate_key_material",
                ],
            } for item in section["files"] if item["private_key"] is True]
            self.assertEqual(len(config["approved_files"]), 2)
            configuration.write_text(json.dumps(config), encoding="utf-8")
            accepted = collect(configuration)
            self.assertEqual(len(accepted["files"]), len(section["files"]))
            self.assertEqual(len(accepted["approved_files"]), 2)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, accepted), State.OK)
            # A harmless content change still invalidates the exact-file approval.
            with key.open("ab") as handle:
                handle.write(b"\n")
            section = collect(configuration)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, section), State.CRIT)
            section["observed_at"] = time.time() - 2 * 86400
            self.assertEqual(state_of(check.check_certificate_hygiene_scan, section), State.CRIT)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, section), State.CRIT)
            section["scan"]["complete"] = False
            section["observed_at"] = time.time()
            self.assertEqual(state_of(check.check_certificate_hygiene_scan, section), State.UNKNOWN)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, section), State.CRIT)

    def test_executable_configuration_failure_is_unknown(self):
        with tempfile.TemporaryDirectory(prefix="certificate-hygiene-missing-") as directory:
            section = collect(Path(directory) / "missing.json")
            self.assertEqual(state_of(check.check_certificate_hygiene_scan, section), State.UNKNOWN)
            self.assertEqual(state_of(check.check_certificate_hygiene_findings, section), State.UNKNOWN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
