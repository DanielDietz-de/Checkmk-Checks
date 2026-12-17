import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROOT = Path(__file__).parents[1]
PIN_MODULE_PATH = ROOT / "tools" / "ci" / "pin_supply_chain.py"
GUARD_MODULE_PATH = ROOT / "tools" / "ci" / "repository_guard.py"
pinning = load_module(PIN_MODULE_PATH, "pin_supply_chain_test")
guard = load_module(GUARD_MODULE_PATH, "repository_guard_test")


class SupplyChainPinningTests(unittest.TestCase):
    def test_pinning_is_idempotent_and_retains_source_tags(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workflow_dir = root / ".github" / "workflows"
            workflow_dir.mkdir(parents=True)
            workflow = workflow_dir / "ci.yml"
            workflow.write_text(
                "steps:\n"
                "  - uses: actions/checkout@v6\n"
                "env:\n"
                "  IMAGE: checkmk/check-mk-community:2.5.0p9\n",
                encoding="utf-8",
            )
            action_sha = "a" * 40
            image_digest = "sha256:" + "b" * 64
            with mock.patch.object(pinning, "resolve_action", return_value=action_sha), mock.patch.object(
                pinning, "resolve_image", return_value=image_digest
            ):
                first_lock, first_changed = pinning.pin_workflow(workflow, write=True)
            self.assertTrue(first_changed)
            self.assertEqual(
                first_lock["actions"]["actions/checkout@v6"]["commit"], action_sha
            )
            self.assertEqual(
                first_lock["images"]["checkmk/check-mk-community:2.5.0p9"]["digest"],
                image_digest,
            )

            second_lock, second_changed = pinning.pin_workflow(workflow, write=False)
            self.assertFalse(second_changed)
            self.assertIn("actions/checkout@v6", second_lock["actions"])
            self.assertIn(
                "checkmk/check-mk-community:2.5.0p9", second_lock["images"]
            )

    def test_existing_tagged_digest_is_immutable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workflow_dir = root / ".github" / "workflows"
            workflow_dir.mkdir(parents=True)
            workflow = workflow_dir / "ci.yml"
            digest = "sha256:" + "d" * 64
            workflow.write_text(
                "env:\n"
                f"  IMAGE: checkmk/check-mk-community:2.5.0p9@{digest}\n",
                encoding="utf-8",
            )

            locks, changed = pinning.pin_workflow(workflow, write=False)

            self.assertFalse(changed)
            self.assertEqual(pinning.validate_locked_workflows(root), [])
            self.assertEqual(
                locks["images"]["checkmk/check-mk-community:2.5.0p9"],
                {
                    "repository": "checkmk/check-mk-community",
                    "source_tag": "2.5.0p9",
                    "digest": digest,
                },
            )

    def test_nested_action_path_is_preserved_and_pinned(self):
        with tempfile.TemporaryDirectory() as temporary:
            workflow = Path(temporary) / "workflow.yml"
            workflow.write_text(
                "steps:\n  - uses: github/codeql-action/upload-sarif@v3\n",
                encoding="utf-8",
            )
            sha = "c" * 40
            with mock.patch.object(pinning, "resolve_action", return_value=sha):
                locks, changed = pinning.pin_workflow(workflow, write=True)
            self.assertTrue(changed)
            text = workflow.read_text(encoding="utf-8")
            self.assertIn(f"github/codeql-action/upload-sarif@{sha} # v3", text)
            entry = locks["actions"]["github/codeql-action/upload-sarif@v3"]
            self.assertEqual(entry["repository"], "github/codeql-action")
            self.assertEqual(entry["action_path"], "/upload-sarif")

    def test_mutable_dependencies_are_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workflow_dir = root / ".github" / "workflows"
            workflow_dir.mkdir(parents=True)
            (workflow_dir / "ci.yml").write_text(
                "steps:\n  - uses: actions/checkout@v6\n"
                "env:\n  IMAGE: checkmk/check-mk-raw:2.4.0p34\n",
                encoding="utf-8",
            )
            errors = pinning.validate_locked_workflows(root)
            self.assertEqual(len(errors), 2)
            self.assertTrue(any("mutable action" in error for error in errors))
            self.assertTrue(any("mutable image" in error for error in errors))


class RepositoryGuardTests(unittest.TestCase):
    def test_pull_request_diff_uses_merge_base(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.object(
                guard,
                "git_output",
                return_value="example/src/plugin.py\n",
            ) as git_output:
                paths = guard.changed_files(root, "base-sha", "head-sha")

            git_output.assert_called_once_with(
                root,
                "diff",
                "--name-only",
                "--diff-filter=ACMR",
                "base-sha...head-sha",
            )
            self.assertEqual(paths, [root / "example/src/plugin.py"])

    def test_changed_source_rejects_eval_shell_and_verify_false(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "package" / "src" / "plugin.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "import requests, subprocess\n"
                "eval('1')\n"
                "subprocess.run(['true'], shell=True)\n"
                "requests.get('https://example', verify=False)\n",
                encoding="utf-8",
            )
            errors = guard.validate_changed_source(root, [source])
            self.assertTrue(any("eval" in error for error in errors))
            self.assertTrue(any("shell=True" in error for error in errors))
            self.assertTrue(any("verify=False" in error for error in errors))

    def test_inline_reviewed_exception_is_honored_by_ast_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "package" / "src" / "plugin.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "import requests\n"
                "requests.get('https://lab.example', verify=False)  "
                "# security-reviewed: isolated appliance with pinned network path\n",
                encoding="utf-8",
            )

            self.assertEqual(guard.validate_changed_source(root, [source]), [])

    def test_python_shebang_source_is_scanned_and_requires_tests(self):
        for name in (
            "agent_example", "agent_example.linux", "agent_example.custom", "agent_example.PY"
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                package = root / "example"
                source = package / "src" / "example" / "libexec" / name
                source.parent.mkdir(parents=True)
                source.write_text(
                    "#!/usr/bin/env python3\n"
                    "import requests, subprocess\n"
                    "eval('1')\n"
                    "subprocess.run(['true'], shell=True)\n"
                    "requests.get('https://example.invalid', verify=False)\n",
                    encoding="utf-8",
                )
                (package / "src" / "info").write_text(
                    repr(
                        {
                            "name": "example",
                            "version": "1.0.0",
                            "files": {"cmk_addons_plugins": [f"example/libexec/{name}"]},
                        }
                    ),
                    encoding="utf-8",
                )

                source_errors = guard.validate_changed_source(root, [source])
                test_errors = guard.validate_changed_packages_have_tests(root, [source])

                self.assertTrue(any("eval" in error for error in source_errors))
                self.assertTrue(any("shell=True" in error for error in source_errors))
                self.assertTrue(any("verify=False" in error for error in source_errors))
                self.assertEqual(len(test_errors), 1)

    def test_changed_package_source_requires_tests(self):
        sources = {
            "check.py": "VALUE = 1\n",
            "collector.ps1": "#requires -Version 5.1\nWrite-Output 'status'\n",
            "common.psm1": "#requires -Version 5.1\nfunction Get-State { return 1 }\n",
            "collector.linux": "#!/bin/bash\nprintf 'status\\n'\n",
            "collector.aix": "#!/usr/bin/ksh\nprintf 'status\\n'\n",
        }
        for name, text in sources.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                package = root / "example"
                source = package / "src" / "agents" / "plugins" / name
                source.parent.mkdir(parents=True)
                source.write_text(text, encoding="utf-8")
                (package / "src" / "info").write_text(
                    repr(
                        {
                            "name": "example",
                            "version": "1.0.0",
                            "files": {"agents": [f"plugins/{name}"]},
                        }
                    ),
                    encoding="utf-8",
                )
                errors = guard.validate_changed_packages_have_tests(root, [source])
                self.assertEqual(len(errors), 1)
                tests = package / "tests"
                tests.mkdir()
                (tests / "test_check.py").write_text(
                    "def test_ok(): assert True\n", encoding="utf-8"
                )
                self.assertEqual(
                    guard.validate_changed_packages_have_tests(root, [source]), []
                )

    def test_metadata_consistency_is_enforced_only_for_touched_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "example"
            (package / "src").mkdir(parents=True)
            base = {
                "name": "example",
                "version": "1.0.0",
                "files": {"cmk_addons_plugins": []},
            }
            (package / "src" / "info").write_text(repr(base), encoding="utf-8")
            conflicting = dict(base, version="2.0.0")
            (package / "src" / "info.json").write_text(
                json.dumps(conflicting), encoding="utf-8"
            )
            self.assertEqual(guard.validate_metadata(root, set()), [])
            errors = guard.validate_metadata(root, {package})
            self.assertTrue(any("version differs" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
