"""Install the Zeek DNS sensor health Linux collector using Checkmk Bakery API v1.

Validate saved host rules even when supplied outside Setup. Reject unknown
keys and never serialize a password, token or API key. No host files are read
on the baking site. A disabled rule yields no artifacts.
"""
import json
from pathlib import Path
import re
import ipaddress

from cmk.base.plugins.bakery.bakery_api.v1 import OS, Plugin, PluginConfig, register


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid collection setting")
    return value


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_\[\]:][a-zA-Z0-9_.:\[\]-]{0,159}", value):
        raise ValueError


def _path(value):
    if (not isinstance(value, str) or not 1 < len(value) <= 512 or not value.startswith("/")
            or ".." in Path(value).parts or not value.isprintable()):
        raise ValueError


def _profiles(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 64:
        raise ValueError
    names, paths = set(), set()
    for entry in rows:
        if not isinstance(entry, dict) or set(entry) != {"name", "server", "zone", "answer", "client"}:
            raise ValueError
        _name(entry["name"])
        zone = entry["zone"].lower().removesuffix(".")
        if (len(zone) > 160 or "." not in zone or
                not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                        for s in zone.split("."))):
            raise ValueError
        for key in ("client", "server", "answer"):
            if not isinstance(entry[key], str):
                raise ValueError
            ipaddress.IPv4Address(entry[key])
        if entry["client"] == entry["server"]:
            raise ValueError
        identity = (entry["client"], entry["server"], zone, entry["answer"])
        if entry["name"] in names or identity in paths:
            raise ValueError
        names.add(entry["name"])
        paths.add(identity)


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

    if set(cfg) not in ({"dns", "paths"}, {"dns", "stats", "paths"}):
        raise ValueError("Unexpected or missing deployment fields")
    _path(cfg["dns"])
    if "stats" in cfg:
        _path(cfg["stats"])
    _profiles(cfg["paths"])
    return interval, cfg


def get_zeek_dns_files(conf):
    """Return one asynchronous Linux plug-in and its header-free JSON settings."""
    try:
        result = normalize(conf)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Invalid zeek_dns deployment rule") from None
    if result is None:
        return
    interval, cfg = result
    payload = json.dumps(cfg, sort_keys=True, ensure_ascii=True)
    if len(payload) + 1 > 8192:
        raise ValueError("Configuration exceeds 8 KiB. Split this scope across collectors.")
    yield Plugin(base_os=OS.LINUX, source=Path("mk_zeek_dns"), interval=interval)
    yield PluginConfig(base_os=OS.LINUX, target=Path("zeek_dns.json"),
                       lines=[payload], include_header=False)


register.bakery_plugin(name="zeek_dns", files_function=get_zeek_dns_files)
