"""Bake bounded certificate hygiene collectors and protected declarative configuration.

This site-side Bakery API v1 plug-in accepts explicit host rules, validates every
scope and resource limit, and produces local Linux/Windows artifacts. It never
reads host files, queries an index, or grants file exceptions. Invalid rules stop
baking instead of silently expanding the requested scope. The Windows launcher
is the only executable plug-in; its PowerShell payload belongs in the agent bin
directory. Relative v1 imports preserve Checkmk 2.4 and 2.5 compatibility.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import ntpath
from pathlib import Path
import posixpath
import re
from typing import Any

from .bakery_api.v1 import OS, Plugin, PluginConfig, SystemBinary, WindowsConfigItems, register

_PROFILES = {
    "standard": {
        "max_seconds": 300, "max_files": 500000,
        "max_candidates": 1000, "max_read_bytes": 1073741824,
    },
    "large": {
        "max_seconds": 1800, "max_files": 2000000,
        "max_candidates": 5000, "max_read_bytes": 8589934592,
    },
}
_BUDGET_LIMITS = {
    "max_seconds": (1, 7200), "max_files": (1, 10000000),
    "max_candidates": (1, 5000), "max_read_bytes": (1024, 68719476736),
}
_TRUSTED_SIDS = [
    "S-1-5-18", "S-1-5-32-544",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
]
_BROAD_SIDS = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545", "S-1-5-32-546"}


def _mapping(value: Any, allowed: set[str], context: str) -> dict:
    """Reject malformed or unknown rule fields before emitting any artifacts."""
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"Invalid certificate hygiene {context}")
    return value


def _integer(value: Any, minimum: int, maximum: int, name: str) -> int:
    """Accept bounded integers only; Boolean and coercible strings are not limits."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid certificate hygiene {name}")
    return value


def _path(value: Any, platform: str) -> str:
    """Normalize absolute local paths while rejecting traversal and control text."""
    maximum = 4096 if platform == "linux" else 2048
    if (not isinstance(value, str) or not value or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Invalid certificate hygiene path")
    if platform == "linux":
        if not value.startswith("/") or ".." in value.split("/"):
            raise ValueError("Linux certificate hygiene paths must be absolute")
        return posixpath.normpath(value)
    if (not re.match(r"^[A-Za-z]:[\\/]", value) or ":" in value[2:]
            or ".." in value.replace("\\", "/").split("/")):
        raise ValueError("Windows certificate hygiene paths must be local drive paths")
    return ntpath.normpath(value)


def _paths(value: Any, platform: str, minimum: int, maximum: int) -> list[str]:
    """Bound path lists and preserve order without duplicated normalized paths."""
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError("Invalid certificate hygiene path list")
    result = []
    seen = set()
    for entry in value:
        path = _path(entry, platform)
        identity = path if platform == "linux" else path.casefold()
        if identity not in seen:
            seen.add(identity)
            result.append(path)
    return result


def _usage(value: Any, platform: str) -> list[dict[str, str]]:
    """Validate path/purpose declarations without inventing evidence of live use."""
    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError("Invalid certificate hygiene known usage")
    result = []
    seen = set()
    for raw in value:
        entry = _mapping(raw, {"path", "purpose"}, "known usage")
        if set(entry) != {"path", "purpose"}:
            raise ValueError("Certificate hygiene use requires path and purpose")
        path = _path(entry["path"], platform)
        purpose = entry["purpose"]
        identity = path if platform == "linux" else path.casefold()
        if (identity in seen or not isinstance(purpose, str) or not purpose.strip()
                or len(purpose) > 160 or any(ord(char) < 32 for char in purpose)):
            raise ValueError("Invalid certificate hygiene use declaration")
        seen.add(identity)
        result.append({"path": path, "purpose": purpose})
    return result


def _platform_config(platform: str, value: Any, budget: dict, use_index_hints: bool) -> dict:
    """Construct one complete collector configuration with platform-specific bounds."""
    trust_key = "allowed_group_ids" if platform == "linux" else "trusted_sids"
    source = _mapping(
        value, {"roots", "excluded_paths", "known_used_files", trust_key,
                "max_file_size", "content_scan_bytes"}, platform + " configuration",
    )
    config = dict(budget)
    config["use_index_hints"] = use_index_hints
    config["roots"] = (
        _paths(source["roots"], platform, 1, 64) if "roots" in source
        else ("auto" if platform == "linux" else None)
    )
    config["excluded_paths"] = _paths(
        source.get("excluded_paths", ["/proc", "/sys", "/dev"] if platform == "linux" else []),
        platform, 0, 256 if platform == "linux" else 128,
    )
    if platform == "linux" and "/" in config["excluded_paths"]:
        raise ValueError("The Linux root directory cannot be excluded")
    config["known_used_files"] = _usage(source.get("known_used_files", []), platform)
    config["max_file_size"] = _integer(
        source.get("max_file_size", 2097152), 1024,
        8388608 if platform == "linux" else 2097152, "max_file_size",
    )
    config["content_scan_bytes"] = _integer(
        source.get("content_scan_bytes", 65536), 1024,
        1048576 if platform == "linux" else 65536, "content_scan_bytes",
    )
    if config["content_scan_bytes"] > config["max_file_size"]:
        raise ValueError("Certificate hygiene prefix exceeds candidate file size")
    trust = source.get(trust_key, [0] if platform == "linux" else list(_TRUSTED_SIDS))
    if not isinstance(trust, list) or len(trust) > 64:
        raise ValueError("Invalid certificate hygiene trust list")
    if platform == "linux":
        config[trust_key] = [_integer(gid, 0, 4294967295, "group id") for gid in trust]
    else:
        for sid in trust:
            if (not isinstance(sid, str) or len(sid) > 184
                    or not re.fullmatch(r"S-1-(?:\d+-){1,14}\d+", sid)
                    or sid in _BROAD_SIDS):
                raise ValueError("Invalid or overly broad certificate hygiene SID")
            parts = sid.split("-")
            if int(parts[2]) > 281474976710655 or any(int(part) > 4294967295 for part in parts[3:]):
                raise ValueError("Certificate hygiene SID component exceeds Windows bounds")
        config[trust_key] = list(dict.fromkeys([*_TRUSTED_SIDS, *trust]))
        if len(config[trust_key]) > 64:
            raise ValueError("Certificate hygiene trust list exceeds 64 SIDs including built-ins")
    return config


def normalize_config(conf: Any) -> dict:
    """Resolve an explicit profile plus optional overrides into bounded host JSON."""
    source = dict(_mapping(
        conf, {"enabled", "profile", "interval", "budgets", "use_index_hints", "linux", "windows",
               "cmk-match-type"},
        "rule",
    ))
    # Checkmk 2.4's public AgentConfig converter adds this framework metadata.
    # Accept only its documented dict marker, never arbitrary unknown rule keys.
    if source.pop("cmk-match-type", "dict") != "dict":
        raise ValueError("Invalid certificate hygiene framework match type")
    enabled = source.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("Invalid certificate hygiene deployment toggle")
    if not enabled:
        return {"enabled": False}
    profile = source.get("profile", "standard")
    if not isinstance(profile, str) or profile not in _PROFILES:
        raise ValueError("Invalid certificate hygiene resource profile")
    overrides = _mapping(source.get("budgets", {}), set(_BUDGET_LIMITS), "budgets")
    budgets = dict(_PROFILES[profile])
    for key, raw in overrides.items():
        budgets[key] = _integer(raw, *_BUDGET_LIMITS[key], key)
    interval = _integer(source.get("interval", 86400), 60, 86400, "interval")
    timeout = budgets["max_seconds"] + 60
    if interval <= timeout:
        raise ValueError("Certificate hygiene interval must exceed the scan watchdog")
    use_index_hints = source.get("use_index_hints", False)
    if type(use_index_hints) is not bool:
        raise ValueError("Invalid certificate hygiene index hint toggle")
    result = {"enabled": True, "interval": interval, "timeout": timeout}
    for platform in ("linux", "windows"):
        result[platform] = _platform_config(
            platform, source.get(platform, {}), budgets, use_index_hints,
        )
        _json_lines(result[platform])
    return result


def _json_lines(config: dict) -> list[str]:
    """Serialize plain JSON within the collectors' protected-config size boundary."""
    encoded = json.dumps(config, ensure_ascii=True, indent=2, sort_keys=True)
    if len((encoded + "\n").encode("ascii")) > 65536:
        raise ValueError("Certificate hygiene generated JSON exceeds 64 KiB")
    return encoded.splitlines()


def get_certificate_hygiene_files(conf: Any) -> Iterator[Plugin | PluginConfig | SystemBinary]:
    """Yield per-OS files with one Windows launcher and a timeout tied to its budget."""
    config = normalize_config(conf)
    if not config["enabled"]:
        return
    yield Plugin(
        base_os=OS.LINUX, source=Path("mk_certificate_hygiene"),
        interval=config["interval"],
    )
    yield PluginConfig(
        base_os=OS.LINUX, target=Path("certificate_hygiene.json"),
        lines=_json_lines(config["linux"]), include_header=False,
    )
    yield Plugin(
        base_os=OS.WINDOWS, source=Path("mk_certificate_hygiene.cmd"),
        interval=config["interval"], timeout=config["timeout"], retry_count=0,
    )
    yield SystemBinary(
        base_os=OS.WINDOWS, source=Path("plugins/mk_certificate_hygiene.ps1"),
        target=Path("mk_certificate_hygiene.ps1"),
    )
    yield PluginConfig(
        base_os=OS.WINDOWS, target=Path("certificate_hygiene.windows.json"),
        lines=_json_lines(config["windows"]), include_header=False,
    )


def get_certificate_hygiene_windows_config(conf: Any) -> Iterator[WindowsConfigItems]:
    """Merge a narrow legacy-PS1 suppression without replacing other execution rules."""
    if normalize_config(conf)["enabled"]:
        yield WindowsConfigItems(
            path=["plugins", "execution"],
            content=[{"pattern": "mk_certificate_hygiene.ps1", "run": False}],
        )


register.bakery_plugin(
    name="certificate_hygiene",
    files_function=get_certificate_hygiene_files,
    windows_config_function=get_certificate_hygiene_windows_config,
)
