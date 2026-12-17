"""Package-local contracts for zeek_monitor. Run with pytest or --installed in a clean site.

Source tests stub only registrations and the Checkmk result types. Installed
mode requires the real rules, registered Bakery function and agent plug-in.
All measurements are synthetic. The collector reads local files only.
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


NAME = "zeek_monitor"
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
FIXTURE = {
    "cluster": {"-": [1, 1, 1]},
    "peers": {"worker-1": [NOW, 100, 1, 2, 3, 4, 500]},
    "captures": {"worker-1": [NOW, 500, 0, 1, 0.02]},
    "loss": {"worker-1": [NOW, 100, 0, 0]},
    "processes": {"worker-1": [NOW, 1024, 10, 1, 10]},
    "logs": {"conn": [NOW, 450, 1]},
}
CHECKS = [
    ("zeek_monitor_inventory", "cluster", None),
    ("zeek_monitor_peer", "peers", "worker-1"),
    ("zeek_monitor_capture", "captures", "worker-1"),
    ("zeek_monitor_process", "processes", "worker-1"),
    ("zeek_monitor_loss", "loss", "worker-1"),
    ("zeek_monitor_log", "logs", "conn"),
]


def record(peer="worker-1", ts=NOW, **fields):
    """Minimal real stats.log schema. A non-capture peer need not provide drop counters."""
    return dict(peer=peer, ts=ts, mem=150, events_proc=2, pkts_proc=1000, active_tcp_conns=2,
                active_udp_conns=10, active_icmp_conns=0, **fields)


def write_log(directory, name, *rows):
    path = Path(directory) / (name + ".log")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def sample(directory, **options):
    return snapshot(agent.collect({**CONFIG, "directory": str(directory), **options}))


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
        # A slow source must not silently cancel the deadline for the next.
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
            for check, key, item in CHECKS:
                svc = list(getattr(ck, "discover_" + check)(snapshot()))
                self.assertEqual(len(svc), len(FIXTURE[key]))
                if item:
                    self.assertIn(item, {s.item for s in svc})
                    self.assertEqual(status(check, snapshot(), "retired"),
                                     ck.State.OK if key == "logs" else ck.State.CRIT)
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

    def test_config_contract(self):
        for changes in ({"expected_peers": ["bad/path"]}, {"expected_captures": ["x", "x"]},
                        {"minimum_captures": True}, {"minimum_captures": 257}, {"required_logs": [".."]},
                        {"discover_logs": 1}, {"telemetry": "false"}, {"directory": "/path/../file"},
                        {"directory": "relative"}, {"directory": "/"}, {"extra": "blocked"}):
            cfg = {**CONFIG, **changes}
            with self.assertRaises(ValueError):
                list(bake(cfg))
            with self.assertRaises(ValueError):
                agent._validate(cfg)
        cfg = {**CONFIG, "expected_peers": ["manager"], "expected_captures": ["worker-1"],
               "capture_loss": True, "minimum_captures": 1, "telemetry": True, "required_logs": ["conn"]}
        self.assertEqual(json.loads(list(bake(cfg))[1].lines[0]), cfg)
        self.assertEqual(agent._validate(cfg), None)

    def test_standalone_without_dns_and_idle(self):
        with tempfile.TemporaryDirectory() as td:
            row = record("zeek", pkts_dropped=0)
            row["pkts_proc"] = 0
            write_log(td, "stats", row)
            data = sample(td)
            self.assertEqual(status("zeek_monitor_inventory", data), ck.State.OK)
            self.assertEqual(status("zeek_monitor_peer", data, "zeek"), ck.State.OK)
            self.assertEqual(status("zeek_monitor_capture", data, "zeek"), ck.State.OK)
            self.assertFalse(any(getattr(r, "name", "") == "zeek_monitor_drop_pct"
                                 for r in evaluate("zeek_monitor_capture", data, "zeek")))
            for k in ("processes", "logs", "loss"):
                self.assertEqual(data["tables"][k], {})

    def test_interleaved_cluster_worker_visibility_and_old_rows(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record("manager"), record("worker-1", pkts_dropped=50),
                      record("worker-1", NOW-30, pkts_dropped=0), record("worker-2", pkts_dropped=0))
            data = sample(td, minimum_captures=2)
            self.assertEqual(status("zeek_monitor_inventory", data), ck.State.OK)
            self.assertEqual(len(list(ck.discover_zeek_monitor_peer(data))), 3)
            self.assertEqual(len(list(ck.discover_zeek_monitor_capture(data))), 2)
            self.assertEqual(status("zeek_monitor_capture", data, "worker-1"), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_capture", data, "worker-2"), ck.State.OK)
            write_log(td, "stats", record("worker-2", pkts_dropped=0))
            data = sample(td, expected_peers=["manager"], expected_captures=["worker-1"])
            self.assertEqual(status("zeek_monitor_inventory", data), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_peer", data, "manager"), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_capture", data, "worker-1"), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_inventory", sample(td, minimum_captures=2)), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_capture", sample(td), "worker-1"), ck.State.CRIT)

    def test_stale_worker_not_hidden_and_clock_error(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record("old", NOW-690, pkts_dropped=0), record("manager"))
            data = sample(td)
            self.assertEqual(status("zeek_monitor_inventory", data), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_peer", data, "old"), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_peer", data, "manager"), ck.State.OK)
            write_log(td, "stats", record("manager", NOW+100))
            self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)

    def test_worker_missing_counter_and_per_source_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record(), record("worker-2", pkts_dropped=0))
            data = sample(td, expected_captures=["worker-1"], telemetry=True, capture_loss=True)
            self.assertEqual(status("zeek_monitor_inventory", data), ck.State.UNKNOWN)
            self.assertEqual(status("zeek_monitor_capture", data, "worker-1"), ck.State.UNKNOWN)
            self.assertEqual(status("zeek_monitor_capture", data, "worker-2"), ck.State.OK)
            self.assertEqual(status("zeek_monitor_process", data, "worker-2"), ck.State.UNKNOWN)
            self.assertEqual(status("zeek_monitor_loss", data, "worker-2"), ck.State.UNKNOWN)

    def test_drop_lag_and_thresholds(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record(pkts_dropped=5, pkt_lag=5.1))
            rows = evaluate("zeek_monitor_capture", sample(td), "worker-1")
            self.assertEqual([r.state for r in rows if hasattr(r, "state")], [ck.State.WARN, ck.State.CRIT])
            self.assertEqual(status("zeek_monitor_capture", sample(td), "worker-1",
                                    drops_warn=100), ck.State.UNKNOWN)

    def test_native_tsv_and_incomplete_writes(self):
        with tempfile.TemporaryDirectory() as td:
            row = record("single", pkts_dropped=0)
            fields = "#fields\t" + "\t".join(row) + "\n"
            values = "\t".join(str(v) for v in row.values()) + "\n"
            path = Path(td)/"stats.log"
            path.write_text("#separator \\x09\n" + fields + values + "unfinished")
            self.assertEqual(status("zeek_monitor_peer", sample(td), "single"), ck.State.OK)
            path.write_text(fields + values*5 + "unfinished")
            fd = os.open(td, os.O_DIRECTORY)
            try:
                self.assertEqual(list(agent._records(fd, "stats", 2*len(values)+12)), [row, row])
            finally:
                os.close(fd)
            path.write_text(fields + "wrong\tcolumns\n")
            self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)
            path.write_text(fields + values.replace("\t0\n", "\t-\n"))
            self.assertEqual(sample(td)["tables"]["captures"], {})

    def test_symlinks_duplicates_dead_sources_and_bad_input(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            other = write_log(td, "other", record())
            path = directory/"stats.log"
            for bad in (b"", b"partial", b'x'*65537+b'\n', b'{"peer":"a","peer":"b"}\n',
                        b'{"ts":NaN,"peer":"worker"}\n'):
                path.write_bytes(bad)
                self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)
            write_log(td, "stats", record(), record(pkts_dropped=0))
            self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)
            path.unlink()
            path.symlink_to(other)
            self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)
            path.unlink()
            os.mkfifo(path)
            self.assertEqual(status("zeek_monitor_inventory", sample(td)), ck.State.UNKNOWN)

    def test_activity_only_and_required_logs(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record())
            log = write_log(td, "ssh", {"private": "do-not-export"})
            os.utime(log, (NOW-2000, NOW-2000))
            data = sample(td, required_logs=["http"])
            self.assertNotIn("do-not-export", json.dumps(data))
            self.assertEqual(status("zeek_monitor_log", data, "http"), ck.State.CRIT)
            self.assertEqual(status("zeek_monitor_log", data, "ssh"), ck.State.OK)
            data = sample(td, discover_logs=False, required_logs=["ssh"])
            self.assertEqual(status("zeek_monitor_log", data, "ssh"), ck.State.CRIT)
            self.assertEqual(len(list(ck.discover_zeek_monitor_log(data))), 1)
            write_log(td, "ssh")
            self.assertEqual(status("zeek_monitor_log", sample(td, required_logs=["ssh"]), "ssh"), ck.State.CRIT)
            log.unlink()
            log.symlink_to(Path(td)/"stats.log")
            self.assertEqual(status("zeek_monitor_log", sample(td, required_logs=["ssh"]), "ssh"), ck.State.UNKNOWN)

    def test_telemetry_deviation_and_restart(self):
        def proc(ts, started, user):
            return [dict(ts=ts, peer="worker-1", name=k, value=v)
                    for k, v in zip(agent.PROCESS, [user, 2.0, started, 1024, 22])]

        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record())
            for start, user, state in ((NOW-600, 60, ck.State.WARN), (NOW-1, 2, ck.State.UNKNOWN),
                                       (NOW-600, 1, ck.State.UNKNOWN), (NOW-600, 66, ck.State.CRIT)):
                write_log(td, "telemetry", *proc(NOW, start, user), *proc(NOW-60, NOW-600, 6))
                data = sample(td, telemetry=True)
                self.assertEqual(status("zeek_monitor_process", data, "worker-1"), state)
            write_log(td, "telemetry", *proc(NOW-300, NOW-600, 5))
            self.assertEqual(status("zeek_monitor_process", sample(td, telemetry=True), "worker-1"), ck.State.CRIT)

    def test_loss_requires_ack_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            write_log(td, "stats", record(pkts_dropped=0))
            for acks, pct, state in ((0, 0, ck.State.UNKNOWN), (20, 5, ck.State.WARN),
                                     (10, 10, ck.State.CRIT), (100, 0, ck.State.UNKNOWN)):
                write_log(td, "capture_loss", {"ts": NOW, "peer": "worker-1", "acks": acks,
                                               "gaps": 1, "percent_lost": pct})
                self.assertEqual(status("zeek_monitor_loss", sample(td, capture_loss=True), "worker-1"), state)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
