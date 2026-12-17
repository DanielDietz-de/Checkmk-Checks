"""Package-local contracts for powerdns_recursor. Run with pytest or --installed in a clean site.

Source tests stub only registrations and the Checkmk result types. Installed
mode requires the real rules, registered Bakery function and agent plug-in.
All measurements are synthetic. Network tests use ephemeral loopback ports.
"""
import ast
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


NAME = "powerdns_recursor"
NATIVE = __name__ == "__main__" and "--installed" in sys.argv
BASE = Path(__file__).resolve().parents[1]
NOW = int(time.time())


def load_source(path, tag):
    """Import the same executable file shipped in the agent archive."""
    loader = importlib.machinery.SourceFileLoader(NAME + "_" + tag, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def load_plugins():
    if NATIVE:
        site = Path(os.environ["OMD_ROOT"])
        agents = site / "local/share/check_mk/agents"
        check = importlib.import_module(f"cmk_addons.plugins.{NAME}.agent_based.{NAME}")
        reg_api = importlib.import_module("cmk.base.api.bakery.register")
        entry = reg_api.get_bakery_plugins()[NAME]
        bakery = importlib.import_module(entry.files_function.__module__)
        assert Path(bakery.__file__).resolve() == (site / f"local/lib/python3/cmk/base/cee/plugins/bakery/{NAME}.py").resolve()
    else:
        agents = BASE / "src/agents"
        state = SimpleNamespace(OK=0, WARN=1, CRIT=2, UNKNOWN=3)
        api = SimpleNamespace(AgentSection=SimpleNamespace, CheckPlugin=SimpleNamespace,
                              Service=SimpleNamespace, State=state, Result=SimpleNamespace,
                              Metric=lambda *a, **k: SimpleNamespace(name=a[0], value=a[1]), get_value_store=dict)
        baking = SimpleNamespace(OS=SimpleNamespace(LINUX="linux"), Plugin=SimpleNamespace,
                                 PluginConfig=SimpleNamespace, register=SimpleNamespace(bakery_plugin=lambda **kw: None))
        with patch.dict(sys.modules, {"cmk.agent_based.v2": api,
                                      "cmk.base.plugins.bakery.bakery_api.v1": baking}):
            check = load_source(BASE / f"src/{NAME}/agent_based/{NAME}.py", "check")
            bakery = load_source(BASE / f"src/lib/python3/cmk/base/cee/plugins/bakery/{NAME}.py", "bakery")
    return agents, check, bakery, load_source(agents / "plugins" / ("mk_" + NAME), "collector")


AGENTS, ck, bk, agent = load_plugins()
CONFIG = json.loads((AGENTS / "config" / (NAME + ".json")).read_text())
bake = getattr(bk, "get_" + NAME + "_files")
parse = getattr(ck, "parse_" + NAME)
FIXTURE = {"counters": {"-": [120, 1, 50, 70]}, "zones": {"rpz": [1, 2, 3, 0]}}


def snapshot(tables=None, ts=NOW):
    """Build the same sep(0) envelope as the actual host plug-in."""
    return parse([[json.dumps([1, ts, FIXTURE if tables is None else tables])]])


def evaluate(check, section, item=None, **settings):
    args = [settings, section] if item is None else [item, settings, section]
    return list(getattr(ck, "check_" + check)(*args))


def status(check, section, item=None, **settings):
    return evaluate(check, section, item, **settings)[0].state


class Contract(unittest.TestCase):
    def test_artifact_and_form(self):
        if NATIVE:
            forms = importlib.import_module(f"cmk_addons.plugins.{NAME}.rulesets.{NAME}")
            self.assertEqual(set(forms._deployment().elements), set(CONFIG) | {"interval", "enabled"})
            self.assertEqual(set(forms._thresholds().elements), set(ck.DEFAULTS))
            self.assertEqual(getattr(forms, "rule_spec_" + NAME + "_bakery").name, NAME)
        else:
            manifest = ast.literal_eval((BASE / "src/info").read_text())
            self.assertEqual(manifest["name"], NAME)
            inventory = {("agents/" if k == "agents" else "lib/" if k == "lib" else "") + path
                         for k, paths in manifest["files"].items() for path in paths}
            actual = {f.relative_to(BASE / "src").as_posix() for f in (BASE / "src").rglob("*")
                      if f.is_file() and f.name != "info" and "__pycache__" not in f.parts}
            self.assertEqual(actual, inventory)
        self.assertTrue(os.access(AGENTS / "plugins" / ("mk_" + NAME), os.X_OK))

    def test_bake_and_remove(self):
        rule = {**CONFIG, "cmk-match-type": "dict", "interval": 45, "enabled": True}
        plugin, config = list(bake(conf=rule))
        self.assertEqual(plugin.interval, 45)
        self.assertEqual(plugin.source, Path("mk_" + NAME))
        self.assertEqual(config.target, Path(NAME + ".json"))
        self.assertFalse(config.include_header)
        self.assertEqual(json.loads("\n".join(config.lines)), CONFIG)
        self.assertEqual(list(bake({**rule, "enabled": False})), [])
        for extra in ({"key": "do-not-export"}, {"interval": True}, {"interval": 61}, {"enabled": "false"}):
            with self.assertRaises(ValueError):
                list(bake({**rule, **extra}))

    def test_protected_files_and_failure_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config"
            path.write_text(json.dumps(CONFIG))
            path.chmod(0o644)
            self.assertEqual(agent._load(str(path)), CONFIG)
            with self.assertRaises(ValueError):
                agent._load(str(path), private=True)
            path.chmod(0o600)
            link = path.with_suffix(".link")
            link.symlink_to(path)
            with self.assertRaises(OSError):
                agent._load(str(link))
            for bad in (b'{"x":1,"x":2}', b"x" * 8193, b"not-json-private"):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    agent._load(str(path))
            output = io.StringIO()
            with patch.object(agent, "CONFIG", str(path)), contextlib.redirect_stdout(output):
                agent.main()
            header, data = output.getvalue().splitlines()
            self.assertEqual(header, f"<<<{NAME}:sep(0)>>>")
            self.assertNotIn("private", data)
            self.assertIn("error", parse([[data]]))

    def test_whole_sample_watchdog_and_recovery(self):
        # A timeout of one API must not silently cancel the deadline for the next.
        with self.assertRaises(agent._Expired):
            agent._attempt(agent._deadline)
        for value in (agent._Expired(), FIXTURE):
            output = io.StringIO()
            with patch.object(agent, "_snapshot", side_effect=[value]), contextlib.redirect_stdout(output):
                agent.main()
            header, data = output.getvalue().splitlines()
            self.assertEqual(header, f"<<<{NAME}:sep(0)>>>")
            parsed = parse([[data]])
            if isinstance(value, Exception):
                self.assertIn("error", parsed)
            else:
                self.assertEqual(parsed["tables"], FIXTURE)

    def test_discovery_state_and_malformed_data(self):
        with patch.object(ck, "get_value_store", return_value={}, create=True):
            for check, key, item in [["powerdns_recursor","counters",None],["powerdns_recursor_rpz","zones","rpz"]]:
                svc = list(getattr(ck, "discover_" + check)(snapshot()))
                self.assertEqual(len(svc), len(FIXTURE[key]))
                if item:
                    self.assertIn(item, {s.item for s in svc})
                    self.assertEqual(status(check, snapshot(), "retired"), ck.State.CRIT)
                self.assertEqual(status(check, snapshot(), item), ck.State.OK)
                self.assertEqual(status(check, snapshot(ts=NOW-181), item), ck.State.UNKNOWN)
                self.assertEqual(status(check, snapshot(ts=NOW+90), item), ck.State.UNKNOWN)
                self.assertEqual(status(check, snapshot(), item, max_age=1), ck.State.UNKNOWN)
                for bad in ([], [["null"]], [["[]"], ["[]"]], [["{" * 524289]],
                            [['[1,2,{"n":1,"n":1}]']], [["broken"]]):
                    self.assertEqual(status(check, parse(bad), item), ck.State.UNKNOWN)
                for v in (None, [-1], [True], [float("nan")], ["bad"]):
                    malformed = {**FIXTURE, key: {item or "-": v}}
                    self.assertEqual(status(check, snapshot(malformed), item), ck.State.UNKNOWN)

    def test_api_security_and_limits(self):
        cfg = {"port": 8082, "key": "fixture-local"}
        with patch.object(agent.http.client, "HTTPConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status, response.read.return_value = 200, b'{}'
            self.assertEqual(agent._api(cfg, ""), {})
            client.assert_called_with("127.0.0.1", 8082, timeout=1.5)
            request = client.return_value.request
            self.assertEqual(request.call_args.args, ("GET", "/api/v1/servers/localhost"))
            for code, body in [(302, b'{}'), (401, b'{}'), (200, b'x'*2000001), (200, b'{"a":1,"a":2}')]:
                response.status, response.read.return_value = code, body
                with self.assertRaises(ValueError):
                    agent._api(cfg, "")
            for key in ["", "bad\nheader", "REPLACE_LOCALLY"]:
                with self.assertRaises(ValueError):
                    agent._api({**cfg, "key": key}, "")
            with patch.object(agent, "_api", side_effect=TimeoutError):
                self.assertIsNone(agent._attempt(agent._api, cfg, ""))

    def test_all_zones_and_required_baseline(self):
        keys = ["questions", "servfail-answers", "cache-hits", "cache-misses"]
        stats = [{"name": n, "type": "StatisticItem", "value": "3"} for n in keys]
        zone = {"serial": 12, "records": 20, "transfers_failed": 0}
        cfg = {**CONFIG, "required_zones": ["required"]}
        with patch.object(agent, "_api", side_effect=[stats, {"new": zone}]):
            section = snapshot(agent.collect(cfg))
        self.assertEqual({s.item for s in ck.discover_powerdns_recursor_rpz(section)}, {"required", "new"})
        self.assertEqual(status(NAME + "_rpz", section, "required"), ck.State.CRIT)
        self.assertEqual(status(NAME + "_rpz", section, "new"), ck.State.OK)
        with patch.object(agent, "_api", side_effect=[stats + stats, {"new": zone}]):
            partial = snapshot(agent.collect(cfg))
            self.assertEqual(status(NAME, partial), ck.State.UNKNOWN)
            self.assertEqual(status(NAME + "_rpz", partial, "new"), ck.State.OK)
        with self.assertRaises(ValueError):
            list(bake({**cfg, "required_zones": ["a", "a"]}))

    def test_counter_rates_and_restart(self):
        store = {"pdns_baseline": [NOW-10, 100, 1, 45, 55]}
        with patch.object(ck, "get_value_store", return_value=store):
            rows = evaluate(NAME, snapshot())
            self.assertEqual(next(x.value for x in rows if getattr(x, "name", "") == "pdns_questions_rate"), 2)
            reboot = {**FIXTURE, "counters": {"-": [1, 0, 0, 1]}}
            rows = evaluate(NAME, snapshot(reboot, NOW+1))
            self.assertFalse(any(getattr(x, "name", "").endswith("_rate") for x in rows))
            self.assertEqual(store["pdns_baseline"][1:], [1, 0, 0, 1])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
