"""Install the PowerDNS Recursor and RPZ Linux collector using Checkmk Bakery API v1.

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
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_\[\]:][a-zA-Z0-9_.:\[\]-]{0,159}", value):
        raise ValueError


def _baseline(items):
    if not isinstance(items, list) or len(items) > 512 or len(set(items)) != len(items):
        raise ValueError
    for entry in items:
        _name(entry)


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
    cfg.setdefault("required_zones", [])
    if set(cfg) != {"port", "required_zones"}:
        raise ValueError("Unexpected or missing deployment fields")
    _integer(cfg["port"], 1024, 65535)
    _baseline(cfg["required_zones"])
    return interval, cfg


def get_powerdns_recursor_files(conf):
    """Return one asynchronous Linux plug-in and its header-free JSON settings."""
    try:
        result = normalize(conf)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Invalid powerdns_recursor deployment rule") from None
    if result is None:
        return
    interval, cfg = result
    payload = json.dumps(cfg, sort_keys=True, ensure_ascii=True)
    if len(payload) + 1 > 8192:
        raise ValueError("Configuration exceeds 8 KiB. Split this scope across collectors.")
    yield Plugin(base_os=OS.LINUX, source=Path("mk_powerdns_recursor"), interval=interval)
    yield PluginConfig(base_os=OS.LINUX, target=Path("powerdns_recursor.json"),
                       lines=[payload], include_header=False)


register.bakery_plugin(name="powerdns_recursor", files_function=get_powerdns_recursor_files)
