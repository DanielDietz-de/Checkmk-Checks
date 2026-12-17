"""Install the Zeek standalone and cluster Linux collector using Checkmk Bakery API v1.

Validate saved host rules even when supplied outside Setup. Reject unknown
keys and never serialize a password, token or API key. No host files are read
on the baking site. A disabled rule yields no artifacts.
"""
import json
from pathlib import Path
import re

from cmk.base.plugins.bakery.bakery_api.v1 import OS, Plugin, PluginConfig, register


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid collection setting")
    return value


def _name(value):
    """Only allow short, non-path item identifiers on the wire."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,95}", value):
        raise ValueError
    return value


def _validate(cfg):
    """Keep deployment and host settings identical, including inventory bounds."""
    keys = {"directory", "expected_peers", "expected_captures", "minimum_captures",
            "discover_logs", "required_logs", "telemetry", "capture_loss"}
    if type(cfg) is not dict or set(cfg) != keys:
        raise ValueError
    path = cfg["directory"]
    if (not isinstance(path, str) or not 1 < len(path) <= 512 or not path.startswith("/")
            or ".." in Path(path).parts or not path.isprintable() or Path(path).parent == Path(path)):
        raise ValueError
    for key in ("expected_peers", "expected_captures", "required_logs"):
        items = cfg[key]
        if (type(items) is not list or len(items) > 256 or
                len({_name(item) for item in items}) != len(items)):
            raise ValueError
    if type(cfg["minimum_captures"]) is not int or not 0 <= cfg["minimum_captures"] <= 256:
        raise ValueError
    for key in ("telemetry", "capture_loss", "discover_logs"):
        if type(cfg[key]) is not bool:
            raise ValueError


def normalize(conf):
    """Keep deployment controls separate from the exact nonsecret agent contract."""
    if not isinstance(conf, dict):
        raise ValueError("Expected a deployment rule")
    cfg = dict(conf)
    if cfg.pop("cmk-match-type", "dict") != "dict":
        raise ValueError("Unexpected rule composition")
    enabled = cfg.pop("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("Expected a boolean")
    if not enabled:
        return None
    interval = _integer(cfg.pop("interval", 30), 10, 60)

    _validate(cfg)
    return interval, cfg


def get_zeek_monitor_files(conf):
    """Return one asynchronous Linux plug-in and its header-free JSON settings."""
    try:
        result = normalize(conf)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Invalid zeek_monitor deployment rule") from None
    if result is None:
        return
    interval, cfg = result
    payload = json.dumps(cfg, sort_keys=True, ensure_ascii=True)
    if len(payload) + 1 > 8192:
        raise ValueError("Configuration exceeds 8 KiB. Split this scope across collectors.")
    yield Plugin(base_os=OS.LINUX, source=Path("mk_zeek_monitor"), interval=interval)
    yield PluginConfig(base_os=OS.LINUX, target=Path("zeek_monitor.json"),
                       lines=[payload], include_header=False)


register.bakery_plugin(name="zeek_monitor", files_function=get_zeek_monitor_files)
