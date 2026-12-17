"""Package-local contracts for dns_content_probe. Run with pytest or --installed in a clean site.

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
import asyncio
import socket
import struct

NAME = "dns_content_probe"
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
FIXTURE = {"targets": {"primary": [0, 0, 0, 0, 0, 0, 2.1]}, "coverage": {"-": [1]}}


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
            for check, key, item in [["dns_content_probe","targets","primary"],["dns_content_coverage","coverage",None]]:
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

    def test_probe_content_and_failure_modes(self):
        q = agent.packet("proof-abcdef012345.ok.example.test")
        header = q[:2] + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0)
        data = struct.pack("!HHHIH4s", 0xc00c, 1, 1, 1, 4, socket.inet_aton("192.0.2.10"))
        good = header + q[12:] + data
        for response, code in [(good, "ok"), (good[:-1]+b"\x0b", "wrong"),
                               (good[:2]+b"\x83\x80"+good[4:], "wrong"),
                               (good[:2]+b"\x81\x82"+good[4:], "servfail")]:
            self.assertEqual(agent.classify(q, response, False, "192.0.2.10"), code)
        self.assertRaises(ValueError, agent.target, "192.0.2.1")
        item = CONFIG["targets"][0]
        for field in ({"zone": "unsafe\nname.example"}, {"server": "192.0.2.1"}, {"blocked": "false"}):
            with self.assertRaises(ValueError):
                list(bake({"targets": [{**item, **field}]}))
        for counters, level in [([1, 0, 0, 0, 1, 0, 6], ck.State.CRIT),
                                ([1, 0, 0, 0, 0, 0, 6], ck.State.UNKNOWN),
                                ([0, 0, 0, 0, 0, 0, 501], ck.State.WARN)]:
            data = {**FIXTURE, "targets": {"primary": counters}}
            self.assertEqual(status(NAME, snapshot(data), "primary"), level)

    def test_real_udp_tcp_loopback(self):
        """Check all transports with disposable sockets, never a production server."""
        class Resolver(asyncio.DatagramProtocol):
            def reply(self, request):
                name = agent.decode_name(request, 12)[0]
                negative = b".absent." in name or b".signal." in name
                header = struct.pack("!HHHHH", 0x8183 if negative else 0x8180, 1, int(not negative), 0, 0)
                data = b"" if negative else struct.pack("!HHHIH4s", 0xc00c, 1, 1, 1, 4, socket.inet_aton("192.0.2.10"))
                return request[:2] + header + request[12:] + data

            def connection_made(self, transport):
                self.sock = transport

            def datagram_received(self, request, peer):
                self.sock.sendto(self.reply(request), peer)

            async def tcp(self, reader, writer):
                size, = struct.unpack("!H", await reader.readexactly(2))
                data = self.reply(await reader.readexactly(size))
                writer.write(struct.pack("!H", len(data)) + data)
                await writer.drain()
                writer.close()
                await writer.wait_closed()

        async def run():
            resolver = Resolver()
            async with await asyncio.start_server(resolver.tcp, "127.0.0.1", 0) as listener:
                port = listener.sockets[0].getsockname()[1]
                transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: resolver, local_addr=("127.0.0.1", port))
                try:
                    for blocked, expected in [(True, (0, 0, 0)), (False, (1, 1, 2))]:
                        row = await agent._probes("127.0.0.1", port, "example.test", "192.0.2.10", blocked)
                        self.assertEqual(row[:3], expected)
                finally:
                    transport.close()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
