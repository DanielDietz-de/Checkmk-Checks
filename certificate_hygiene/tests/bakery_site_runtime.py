"""Validate installed Bakery v1 artifacts with native APIs in clean Checkmk sites.

This suite proves API construction, packaged source locations and GUI form
loading on the repository matrix. It does not claim an MSI/RPM/DEB was baked in
the Community edition, whose commercial Bakery engine is not available.
"""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import unittest

SITE = Path(os.environ["OMD_ROOT"])
AGENTS = SITE / "local/share/check_mk/agents"
BAKERY = SITE / "local/lib/python3/cmk/base/cee/plugins/bakery/certificate_hygiene.py"


def _load_bakery():
    """Use Checkmk's real plug-in loader and require the canonical MKP registration."""
    registry = importlib.import_module("cmk.base.api.bakery.register")
    plugin = registry.get_bakery_plugins().get("certificate_hygiene")
    if plugin is None:
        raise AssertionError("Native Bakery loader did not register certificate_hygiene")
    module = importlib.import_module(plugin.files_function.__module__)
    if Path(module.__file__).resolve() != BAKERY.resolve():
        raise AssertionError("Bakery registration did not originate from the installed MKP")
    return module


class BakerySiteRuntimeTests(unittest.TestCase):
    """Exercise concrete Checkmk API objects and packaged executable provenance."""

    @classmethod
    def setUpClass(cls):
        cls.bakery = _load_bakery()
        cls.api = importlib.import_module("cmk.base.plugins.bakery.bakery_api.v1")

    def test_native_bakery_artifacts_and_watchdog(self):
        registry = importlib.import_module("cmk.base.api.bakery.register")
        registered = registry.registered_bakery_plugins["certificate_hygiene"]
        artifacts = list(registered.files_function(conf={"profile": "large", "cmk-match-type": "dict"}))
        self.assertEqual(len(artifacts), 5)
        plugins = [item for item in artifacts if isinstance(item, self.api.Plugin)]
        windows = next(item for item in plugins if item.base_os == self.api.OS.WINDOWS)
        self.assertEqual(windows.source, Path("mk_certificate_hygiene.cmd"))
        self.assertEqual(windows.interval, 86400)
        self.assertEqual(windows.timeout, 1860)
        self.assertEqual(windows.retry_count, 0)
        configs = [item for item in artifacts if isinstance(item, self.api.PluginConfig)]
        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertFalse(config.include_header)
            value = json.loads("\n".join(config.lines))
            self.assertEqual(value["max_read_bytes"], 8589934592)
            self.assertEqual(value["max_candidates"], 5000)

    def test_native_artifacts_reference_installed_os_specific_sources(self):
        for artifact in self.bakery.get_certificate_hygiene_files({}):
            if isinstance(artifact, self.api.Plugin):
                prefix = "windows/plugins" if artifact.base_os == self.api.OS.WINDOWS else "plugins"
            elif isinstance(artifact, self.api.SystemBinary):
                prefix = "windows" if artifact.base_os == self.api.OS.WINDOWS else ""
            else:
                continue
            self.assertTrue((AGENTS / prefix / artifact.source).is_file())

    def test_native_windows_execution_list_is_merged(self):
        entry, = self.bakery.get_certificate_hygiene_windows_config({})
        self.assertIsInstance(entry, self.api.WindowsConfigItems)
        self.assertEqual(entry.path, ["plugins", "execution"])
        self.assertEqual(entry.content, [{"pattern": "mk_certificate_hygiene.ps1", "run": False}])

    def test_native_bakery_form_and_generated_linux_config(self):
        from cmk.rulesets.v1.form_specs import Dictionary
        rules = importlib.import_module("cmk_addons.plugins.certificate_hygiene.rulesets.bakery")
        self.assertIsInstance(rules._form(), Dictionary)
        self.assertEqual(rules.rule_spec_certificate_hygiene_bakery.name, "certificate_hygiene")
        loader = importlib.machinery.SourceFileLoader(
            "certificate_hygiene_baked_config_validator", str(AGENTS / "plugins/mk_certificate_hygiene"),
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        collector = importlib.util.module_from_spec(spec)
        loader.exec_module(collector)
        config = self.bakery.normalize_config({"profile": "large"})["linux"]
        self.assertEqual(collector.validate_config(config), config)


    def test_native_bakery_exact_file_acceptance_form_and_payload(self):
        from cmk.rulesets.v1.form_specs import MultipleChoice
        rules = importlib.import_module("cmk_addons.plugins.certificate_hygiene.rulesets.bakery")
        for platform, path in (("linux", "/srv/tls/service.pfx"),
                               ("windows", r"C:\Data\TLS\Service.pfx")):
            with self.subTest(platform=platform):
                field = rules._platform_form(platform).elements["approved_files"].parameter_form
                choices = field.element_template.elements["finding_codes"].parameter_form
                self.assertIsInstance(choices, MultipleChoice)
                self.assertEqual({item.name for item in choices.elements}, self.bakery._FINDING_CODES)
                entry = {
                    "path": path, "sha256": "a" * 64, "owner": "Platform team",
                    "reason": "Approved service copy", "expires": "2099-12-31",
                    "finding_codes": ["unapproved_key_container", "duplicate_key_material"],
                }
                artifacts = list(self.bakery.get_certificate_hygiene_files({
                    "cmk-match-type": "dict", platform: {"approved_files": [entry]},
                }))
                base_os = self.api.OS.LINUX if platform == "linux" else self.api.OS.WINDOWS
                artifact = next(item for item in artifacts
                                if isinstance(item, self.api.PluginConfig) and item.base_os == base_os)
                self.assertEqual(json.loads("\n".join(artifact.lines))["approved_files"], [entry])


if __name__ == "__main__":
    unittest.main(verbosity=2)
