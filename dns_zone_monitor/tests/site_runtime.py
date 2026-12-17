#!/usr/bin/env python3
"""Exercise the installed DNS package against native Checkmk APIs in a test site.

Run after MKP installation as the Checkmk site user, using the site's Python:
    python3 /repository/dns_zone_monitor/tests/site_runtime.py

The script requires a real OMD_ROOT and installed package. It does not import
pytest, substitute Checkmk API stubs, access production DNS, or write site
configuration. Temporary private state and synthetic DNS wire messages exercise
the collector-to-parser-to-native-Result path while AXFR is unavailable.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SITE = Path(os.environ["OMD_ROOT"])
ADDON = SITE / "local/lib/python3/cmk_addons/plugins/dns_zone_monitor"
ENTRYPOINT = ADDON / "libexec/agent_dns_zone_monitor"
if not ENTRYPOINT.is_file():
    raise RuntimeError("DNS Zone Monitor must be installed before site-runtime validation")

# Resolve only installed components. The checked-out source is not an API or
# package fallback: missing runtime modules must fail this validation.
sys.path.insert(0, str(SITE / "local/lib/python3"))
sys.path.insert(0, str(ADDON / "libexec"))

import dns.flags
import dns.message
import dns.query
import dns.rdata
import dns.rdatatype
import dns.rrset

from cmk.agent_based.v2 import Metric, Result, Service, State, TableRow
from cmk.rulesets.v1.form_specs import Dictionary
from cmk.server_side_calls.v1 import SpecialAgentCommand

import dns_zone_core as core

check = importlib.import_module("cmk_addons.plugins.dns_zone_monitor.agent_based.dns_zone_monitor")
rules = importlib.import_module("cmk_addons.plugins.dns_zone_monitor.rulesets.special_agent")
server_calls = importlib.import_module("cmk_addons.plugins.dns_zone_monitor.server_side_calls.special_agent")

ZONE = "example.test."
SERVER = "192.0.2.53"
HOST = "dns-runtime"
ZONE_FILE = """$ORIGIN example.test.
$TTL 300
@ IN SOA ns.example.test. hostmaster.example.test. 1 3600 600 86400 300
@ IN NS ns.example.test.
@ IN MX 10 mail.example.test.
ns IN A 192.0.2.53
mail IN A 192.0.2.25
www IN A 192.0.2.80
_dmarc IN TXT "v=DMARC1; p=reject"
"""


class SiteRuntimeTests(unittest.TestCase):
    """Check installed registration, command construction and actual result classes."""

    def test_native_rules_and_server_side_command(self):
        form = rules._form()
        self.assertIsInstance(form, Dictionary)
        self.assertEqual(rules.rule_spec_dns_zone_monitor.name, "dns_zone_monitor")
        zone_form = form.elements["zones"].parameter_form.element_template
        self.assertIsInstance(zone_form, Dictionary)
        self.assertEqual(zone_form.elements["mode"].parameter_form.prefill.value, "external")

        params = {"zones": [{"zone": ZONE, "mode": "external", "query_servers": [SERVER]}]}
        # The function consumes only HostConfig.name; the returned command is
        # the real public API class and must retain structured JSON arguments.
        commands = list(server_calls.commands(params, SimpleNamespace(name=HOST)))
        self.assertEqual(len(commands), 1)
        self.assertIsInstance(commands[0], SpecialAgentCommand)
        arguments = list(commands[0].command_arguments)
        self.assertEqual(arguments[:3], ["--host", HOST, "--config"])
        self.assertEqual(json.loads(arguments[3]), params)

    def test_native_initial_discovery_and_setup_approval(self):
        """Install the actual package, stage DNS-only records, and approve via native rule parameters."""
        with tempfile.TemporaryDirectory(prefix="dns-discovery-site-runtime-") as directory:
            root = core.private_dir(Path(directory) / "state")
            records = core.snapshot(ZONE, core.dns.zone.from_text(
                ZONE_FILE, origin=ZONE, relativize=False))["records"]
            configuration = {"zone": ZONE, "mode": "external", "discover_authorities": False,
                             "query_servers": [SERVER], "discovery_nsec": False, "discovery_budget": 5}

            def authoritative_answer(query, where, **kwargs):
                self.assertEqual(where, SERVER)
                self.assertFalse(query.flags & dns.flags.RD)
                question = query.question[0]
                owner = question.name.canonicalize().to_text()
                kind = dns.rdatatype.to_text(question.rdtype)
                response = dns.message.make_response(query)
                response.flags |= dns.flags.AA
                rows = [r for r in records if r[0] == owner and r[1] == kind]
                if rows:
                    values = [dns.rdata.from_wire(question.rdclass, question.rdtype, bytes.fromhex(r[3]),
                                                   0, len(r[3]) // 2) for r in rows]
                    response.answer.append(dns.rrset.from_rdata_list(question.name, rows[0][2], values))
                else:
                    response.authority.append(dns.rrset.from_text(ZONE, 300, "IN", "SOA",
                        "ns.example.test. hostmaster.example.test. 1 3600 600 86400 300"))
                return dns.message.from_wire(response.to_wire())

            with patch.object(dns.query, "tcp", side_effect=authoritative_answer), patch.object(
                    core, "collect", side_effect=ValueError("AXFR refused")):
                staged = core.poll(root, HOST, core.validate_config({"zones": [dict(configuration)]})[0])
                self.assertTrue(staged["ok"])
                self.assertEqual(staged["candidate"]["completeness"], "partial")
                parsed = check.parse_dns_zone_monitor([[json.dumps(staged)]])
                rows = list(check.inventory_dns_zone_monitor(parsed))
                self.assertTrue(any(tuple(row.path) == ("networking", "dns_zone_candidates") for row in rows))
                token = staged["candidate"]["ui_token"]
                form = rules._zone()
                self.assertIn("baseline_approval", form.elements)
                self.assertFalse(form.elements["allow_partial_baseline"].parameter_form.prefill.value)
                self.assertIn("transport_policy", form.elements)
                self.assertIn("transfer_policy", form.elements)
                configuration.update(baseline_approval=token, allow_partial_baseline=True,
                                     query_servers=[SERVER, "2001:db8::53"], transport_policy="ipv4",
                                     transfer_policy="disabled")
                params = {"zones": [configuration]}
                command = next(server_calls.commands(params, SimpleNamespace(name=HOST)))
                decoded = json.loads(list(command.command_arguments)[3])
                result = core.poll(root, HOST, core.validate_config(decoded)[0])
                self.assertEqual(result["inventory_source"], "approved_partial_baseline")
                self.assertEqual(result["baseline"]["state"], 1)
                self.assertIsNone(result["candidate"])
                self.assertEqual(result["integrity"]["state"], 0)
                self.assertEqual(result["coverage"]["state"], 1)
                self.assertEqual(result["hash"], staged["candidate"]["hash"])
                self.assertEqual(result["collection"]["state"], 0)
                parsed = check.parse_dns_zone_monitor([[json.dumps(result)]])
                policy = next(row for row in check.inventory_dns_zone_monitor(parsed)
                              if tuple(row.path) == ("networking", "dns_zone_policies"))
                self.assertEqual(policy.inventory_columns["excluded"], 1)
                metrics = list(check.check_dns_zone_monitor(ZONE + " Availability", parsed))
                self.assertTrue(any(isinstance(m, Metric) and m.name == "dns_zone_excluded" for m in metrics))

    def test_installed_entrypoint_help(self):
        completed = subprocess.run(
            [sys.executable, str(ENTRYPOINT), "--help"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertIn("--stage-baseline", completed.stdout)
        self.assertIn("--approve-delegation", completed.stdout)

    def test_native_results_retain_direct_critical_during_axfr_outage(self):
        with tempfile.TemporaryDirectory(prefix="dns-zone-site-runtime-") as directory:
            root = core.private_dir(Path(directory) / "state")
            imports = core.private_dir(root / "imports")
            path = imports / "trusted.zone"
            path.write_text(ZONE_FILE, encoding="utf-8")
            path.chmod(0o600)
            staged = core.stage_baseline(root, HOST, ZONE, "trusted")
            core.approve(root, HOST, ZONE, staged["hash"], 300)
            with core.locked_state(root, HOST, ZONE) as (_, saved):
                approved_records = saved["approved"]["records"]
                approved_at = saved["approved"]["approved_at"]

            configuration = core.validate_config({"zones": [{
                "zone": ZONE,
                "mode": "external",
                "discover_authorities": False,
                "query_servers": [SERVER],
                "sources": ["axfr:" + SERVER],
                "query_budget": 5,
                "collect_budget": 1,
                "change_state": "critical",
            }]})[0]
            calls = []

            def authoritative_answer(query, where, **kwargs):
                self.assertEqual(where, SERVER)
                self.assertFalse(query.flags & dns.flags.RD)
                self.assertGreater(kwargs["timeout"], 0)
                question = query.question[0]
                owner = question.name.canonicalize().to_text()
                kind = dns.rdatatype.to_text(question.rdtype)
                calls.append(("query", owner, kind))
                expected = [entry for entry in approved_records if entry[0] == owner and entry[1] == kind]
                self.assertTrue(expected)
                reply = dns.message.make_response(query)
                reply.flags |= dns.flags.AA
                if owner == "www.example.test." and kind == "A":
                    # A wire-valid manipulated answer while management/AXFR is down.
                    answer = dns.rrset.from_text(owner, expected[0][2], "IN", "A", "192.0.2.99")
                else:
                    values = []
                    for entry in expected:
                        wire = bytes.fromhex(entry[3])
                        values.append(dns.rdata.from_wire(question.rdclass, question.rdtype, wire, 0, len(wire)))
                    answer = dns.rrset.from_rdata_list(question.name, expected[0][2], values)
                reply.answer.append(answer)
                return dns.message.from_wire(reply.to_wire())

            def unavailable_transfer(*_args, **_kwargs):
                calls.append(("collect",))
                raise ValueError("Synthetic AXFR refusal")

            with patch.object(dns.query, "tcp", side_effect=authoritative_answer), patch.object(
                core, "collect", side_effect=unavailable_transfer
            ):
                payload = core.poll(root, HOST, configuration)

            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["collection"]["state"], 1)
            self.assertEqual(payload["resolution"]["state"], 2)
            self.assertEqual(payload["integrity"]["state"], 2)
            self.assertEqual(payload["coverage"]["checked"], payload["coverage"]["expected"])
            self.assertGreater(payload["coverage"]["checked"], 0)
            self.assertFalse(payload["coverage"]["full_zone"])
            self.assertEqual(calls[-1], ("collect",))
            self.assertTrue(all(call[0] == "query" for call in calls[:-1]))

            parsed = check.parse_dns_zone_monitor([[json.dumps(payload, ensure_ascii=True)]])
            services = list(check.discover_dns_zone_monitor(parsed))
            self.assertEqual(len(services), 9)
            self.assertTrue(all(isinstance(service, Service) for service in services))
            result_by_kind = {}
            for service in services:
                output = list(check.check_dns_zone_monitor(service.item, parsed))
                self.assertTrue(output)
                self.assertTrue(all(isinstance(value, (Result, Metric)) for value in output))
                result_by_kind[service.item.rsplit(" ", 1)[1]] = next(
                    value for value in output if isinstance(value, Result)
                )
            for kind in ("Integrity", "Changes", "Resolution"):
                self.assertEqual(result_by_kind[kind].state, State.CRIT, kind)
            self.assertEqual(result_by_kind["Collection"].state, State.WARN)
            self.assertEqual(result_by_kind["Coverage"].state, State.WARN)
            self.assertEqual(result_by_kind["Availability"].state, State.OK)
            self.assertEqual(result_by_kind["Baseline"].state, State.OK)

            rows = list(check.inventory_dns_zone_monitor(parsed))
            policies = [row for row in rows if tuple(row.path) == ("networking", "dns_zone_policies")]
            self.assertEqual(len(policies), 1)
            self.assertEqual(policies[0].inventory_columns["transport"], "strict")
            self.assertEqual(policies[0].inventory_columns["transfer"], "legacy")
            inventory = [row for row in rows if tuple(row.path) == ("networking", "dns_zone_records")]
            self.assertEqual(len(rows), len(approved_records) + 1)
            self.assertEqual(len(inventory), len(approved_records))
            self.assertTrue(all(isinstance(row, TableRow) for row in inventory))
            self.assertTrue(all(row.inventory_columns["source"] == "approved_baseline" for row in inventory))
            self.assertTrue(all(row.inventory_columns["reference_timestamp"] == approved_at for row in inventory))


if __name__ == "__main__":
    unittest.main(verbosity=2)
