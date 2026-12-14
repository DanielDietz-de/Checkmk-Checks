#!/usr/bin/env python3
"""Evaluate bounded certificate-file metadata on the Checkmk server.

Agents read local files; this module never receives or opens key material. Store
matches, declared file use and expiring exact-file approvals are independent
evidence. Findings survive incomplete or stale scans; health is a separate
service. Only the supported public Checkmk agent-based v2 API is used.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import ntpath
import re
import time
import unicodedata

from cmk.agent_based.v2 import AgentSection, CheckPlugin, Metric, Result, Service, State

MAX_SECTION = 4 * 1024 * 1024
MAX_FILES = 5000
_NO_HOST_APPROVALS = object()
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# Only stable file-content assessments may explain an accepted coverage gap.
# Generic catch-all errors, timeouts, parser bounds and traversal failures stay
# unresolved even if their visible inspection_failed finding was accepted.
FILE_ASSESSMENT_ERRORS = {
    "private_key_format_unparsed", "private_key_spki_unavailable", "private_key_header_unparsed",
    "pem_format_unparsed", "protected_or_invalid", "container_not_inspected",
    "ec_curve_unresolved", "multiple_private_keys_uninspected",
    "format_unparsed", "malformed_pem", "container_certificates_unparsed",
    "unsupported_or_invalid_material", "unsupported_pem_material",
    "private_key_block_incomplete", "private_key_parse_failed",
    "pfx_bag_inventory_unverified", "pfx_bounded_import_unavailable",
    "pfx_private_key_identity_unresolved", "key_association_mismatch",
    "material_parse_failed", "container_protected_or_invalid",
}
FINDING_CODES = {
    "key_exposure", "file_replaceable", "permissions_unknown", "inspection_failed",
    "unassigned_private_key", "private_key_protection_unknown", "unassigned_encrypted_key",
    "unapproved_key_container", "container_unknown", "unparsed_candidate",
    "unassigned_public_certificate", "ca_private_key", "weak_certificate_crypto",
    "certificate_not_yet_valid", "certificate_expired", "certificate_expiry",
    "duplicate_key_material",
}
KINDS = {
    "public_certificate", "private_key", "encrypted_private_key",
    "container_private", "container_unknown", "unparsed_certificate",
}
DEFAULT_PARAMETERS = {
    "max_age": 93600,
    "minimum_rsa_bits": 2048,
    "expiry_warning_days": 30,
    "expiry_critical_days": 7,
    "warn_unassigned_public": False,
    "max_details": 40,
    "approved_files": [],
}


def _integer(value, name, maximum=10**12):
    """Reject booleans, negative values and oversized integer counters."""
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Invalid " + name)
    return value


def _number(value, name, minimum=0, maximum=10**12):
    """Accept only finite, bounded JSON numbers, never bool-as-int."""
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError("Invalid " + name)
    if not math.isfinite(value):
        raise ValueError("Invalid " + name)
    return value


def _string(value, name, maximum=4096, empty=True):
    """Bound metadata strings without treating their contents as executable text."""
    if not isinstance(value, str) or len(value) > maximum or (not value and not empty):
        raise ValueError("Invalid " + name)
    return value


def _boolean(value, name, nullable=False):
    """Validate actual JSON booleans and explicitly permitted unknown values."""
    if type(value) is bool or (nullable and value is None):
        return value
    raise ValueError("Invalid " + name)


def _list(value, name, maximum):
    """Reject malformed or oversized collections before visiting their members."""
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError("Invalid " + name)
    return value


def _mapping(value, name):
    """Validate an object before dereferencing untrusted agent fields."""
    if not isinstance(value, dict):
        raise ValueError("Invalid " + name)
    return value


def _fingerprint(value, nullable=False):
    """Return canonical SHA-256 metadata, never fabricate a hash for unreadable files."""
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("Invalid SHA-256 fingerprint")
    return value.lower()


def _unique_pairs(pairs):
    """Reject duplicate JSON object keys rather than silently accepting the last one."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value):
    """Reject JSON NaN and infinity extensions at the protocol boundary."""
    raise ValueError("Non-finite JSON value")


def _certificate(raw):
    """Keep only validated public certificate metadata from an agent record."""
    value = _mapping(raw, "certificate")
    result = {
        "fingerprint": _fingerprint(value.get("fingerprint")),
        "not_before": _number(value.get("not_before"), "not_before", -10**12),
        "not_after": _number(value.get("not_after"), "not_after", -10**12),
    }
    for key in ("key_type", "signature_hash"):
        if key in value:
            result[key] = _string(value[key], key, 64)
    if "key_bits" in value:
        result["key_bits"] = _integer(value["key_bits"], "key_bits", 10**6)
    if "is_ca" in value:
        result["is_ca"] = _boolean(value["is_ca"], "is_ca")
    if value.get("key_fingerprint"):
        result["key_fingerprint"] = _fingerprint(value["key_fingerprint"])
    return result


def _file(raw):
    """Normalize observed file facts; per-file approval and severity flags are ignored."""
    value = _mapping(raw, "file")
    kind = value.get("kind")
    if kind not in KINDS:
        raise ValueError("Invalid candidate kind")
    permissions = value.get("permissions")
    if permissions not in {"restricted", "exposed", "unknown"}:
        raise ValueError("Invalid permissions")
    result = {
        "path": _string(value.get("path"), "path", empty=False),
        "sha256": _fingerprint(value.get("sha256"), nullable=True),
        "kind": kind,
        "private_key": _boolean(value.get("private_key"), "private_key", nullable=True),
        "encrypted": _boolean(value.get("encrypted"), "encrypted", nullable=True),
        "permissions": permissions,
        "writable": _boolean(value.get("writable"), "writable"),
        "installed_match": _boolean(value.get("installed_match"), "installed_match", nullable=True),
        "is_ca_key": _boolean(value.get("is_ca_key"), "is_ca_key", nullable=True),
        "permission_details": [
            _string(x, "permission detail", 512)
            for x in _list(value.get("permission_details", []), "permission details", 20)
        ],
        "references": [
            _string(x, "usage reference", 512, empty=False)
            for x in _list(value.get("references", []), "references", 64)
        ],
        "certificates": [
            _certificate(x) for x in _list(value.get("certificates", []), "certificates", 512)
        ],
        "key_fingerprints": [
            _fingerprint(x)
            for x in _list(value.get("key_fingerprints", []), "key fingerprints", 128)
        ],
        "error": None,
    }
    sources = _list(value.get("discovery_sources", ["filesystem"]), "discovery sources", 2)
    if not sources or any(item not in {"index", "filesystem"} for item in sources) or len(set(sources)) != len(sources):
        raise ValueError("Invalid discovery sources")
    result["discovery_sources"] = sorted(sources)
    # Fact contradictions cannot downgrade key material to a harmless public file.
    if kind == "public_certificate" and (result["private_key"] is not False or result["key_fingerprints"] or result["is_ca_key"] is True):
        raise ValueError("Inconsistent public certificate facts")
    if kind in {"private_key", "encrypted_private_key", "container_private"} and result["private_key"] is not True:
        raise ValueError("Inconsistent private key facts")
    if kind == "private_key" and result["encrypted"] is not False and not (result["encrypted"] is None and value.get("error")):
        raise ValueError("Inconsistent unencrypted key facts")
    if kind == "encrypted_private_key" and result["encrypted"] is not True:
        raise ValueError("Inconsistent encrypted key facts")
    if kind == "container_private" and result["encrypted"] is not False:
        raise ValueError("Inconsistent readable container facts")
    if kind in {"container_unknown", "unparsed_certificate"} and (result["private_key"] is True or result["key_fingerprints"]):
        raise ValueError("Unclassified confirmed private material")
    if result["is_ca_key"] is True and result["private_key"] is not True:
        raise ValueError("CA key without confirmed private material")
    if value.get("error") is not None:
        error = _string(value["error"], "error code", 128, empty=False)
        if not re.fullmatch(r"[A-Za-z0-9_.: -]+", error):
            raise ValueError("Invalid error code")
        result["error"] = error
    return result


def _index_metadata(raw):
    """Validate optional advisory index facts without trusting them as coverage."""
    value = _mapping(raw, "index")
    if value.get("provider") not in {"none", "locate", "plocate", "windows_search"}:
        raise ValueError("Invalid index provider")
    if value.get("status") not in {"disabled", "unavailable", "used", "failed"}:
        raise ValueError("Invalid index status")
    candidates = _integer(value.get("candidates"), "index candidates", 2048)
    inspected = _integer(value.get("inspected"), "index inspected", 2048)
    if inspected > candidates:
        raise ValueError("Inconsistent index counters")
    return {"provider": value["provider"], "status": value["status"],
            "candidates": candidates, "inspected": inspected}


def _scan_limits(raw):
    """Keep the effective host budgets visible; old collectors may omit them."""
    value = _mapping(raw, "scan limits")
    ceilings = {"max_seconds": 7200, "max_files": 10000000,
                "max_candidates": 5000, "max_read_bytes": 68719476736}
    result = {}
    for key, maximum in ceilings.items():
        number = _integer(value.get(key), key, maximum)
        if number < 1:
            raise ValueError("Invalid " + key)
        result[key] = number
    return result


def _payload(raw):
    """Validate the entire declared scan; an empty or malformed report cannot mean OK."""
    value = _mapping(raw, "report")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("Unsupported schema version")
    platform = value.get("platform")
    if platform not in {"linux", "windows"}:
        raise ValueError("Unsupported collector platform")
    scan = _mapping(value.get("scan"), "scan")
    clean = {
        "complete": _boolean(scan.get("complete"), "scan completeness"),
        "limit_reached": _boolean(scan.get("limit_reached"), "limit flag"),
        "duration_seconds": _number(scan.get("duration_seconds"), "scan duration", maximum=86400),
        "roots": [_string(x, "root", empty=False) for x in _list(scan.get("roots"), "roots", 512)],
        "excluded_paths": [
            _string(x, "excluded path", empty=False)
            for x in _list(scan.get("excluded_paths", []), "exclusions", 1024)
        ],
        "errors": [],
    }
    for key in ("scanned_files", "candidate_files", "error_count", "skipped_files",
                "content_scan_bytes", "max_file_size", "total_read_bytes"):
        clean[key] = _integer(scan.get(key), key)
    for entry in _list(scan.get("errors", []), "scan errors", 100):
        entry = _mapping(entry, "scan error")
        code = _string(entry.get("code"), "scan error code", 128, empty=False)
        if not re.fullmatch(r"[A-Za-z0-9_.: -]+", code):
            raise ValueError("Invalid scan error code")
        clean["errors"].append({"code": code, "path": _string(entry.get("path", ""), "error path")})
    if "index" in scan:
        clean["index"] = _index_metadata(scan["index"])
    if "limits" in scan:
        clean["limits"] = _scan_limits(scan["limits"])
    files = [_file(x) for x in _list(value.get("files"), "files", MAX_FILES)]
    if len({x["path"] for x in files}) != len(files):
        raise ValueError("Duplicate file paths")
    if clean["candidate_files"] < len(files) or clean["scanned_files"] < len(files):
        raise ValueError("Inconsistent candidate counters")
    if clean["error_count"] < len(clean["errors"]):
        raise ValueError("Inconsistent error counters")
    if sum(len(x["certificates"]) for x in files) > 10000:
        raise ValueError("Certificate count limit exceeded")
    return {
        "schema_version": 1,
        "collector_version": _string(value.get("collector_version"), "collector version", 64, empty=False),
        "platform": platform,
        "observed_at": _number(value.get("observed_at"), "observation time"),
        "scan": clean,
        "files": files,
        # Validate declarations with the policy, not the file parser: malformed
        # approvals must not erase already proven critical file evidence.
        "approved_files": value.get("approved_files", []),
    }


def parse_certificate_hygiene(string_table):
    """Parse one bounded JSON line; preserve discoverable health on corrupt input."""
    try:
        if len(string_table) != 1 or len(string_table[0]) != 1:
            raise ValueError("Expected one JSON report")
        text = string_table[0][0]
        if not isinstance(text, str) or len(text) > MAX_SECTION:
            raise ValueError("Agent section exceeds size bound")
        return _payload(json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant))
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # Do not echo payloads or exception messages: they are host-controlled.
        return {"error": "Invalid, missing or unsupported certificate scan report"}


def _display(value, limit=500):
    """Prevent host filenames and labels from injecting lines, markup or perfdata."""
    output = []
    for char in str(value)[:limit]:
        if char in "\r\n\t" or unicodedata.category(char).startswith("C") or char in "\u2028\u2029":
            output.append("\\u%04x" % ord(char))
        else:
            output.append({"|": "/", "<": "[", ">": "]"}.get(char, char))
    return "".join(output)


def _approval_path_key(path, platform):
    """Fold only Windows ASCII case; distinct Unicode file names must stay distinct."""
    return ntpath.normpath(path).translate(_ASCII_LOWER) if platform == "windows" else path


def _scoped_approval_path(path, platform):
    """Require a literal absolute file path for a targeted finding acceptance."""
    if (any(ord(char) < 32 or ord(char) == 127 for char in path)
            or any(char in path for char in "*?[]") or path.endswith(("/", "\\"))):
        raise ValueError("Invalid approval path")
    if platform == "windows":
        if (not re.match(r"^[A-Za-z]:[\\/]", path) or ":" in path[2:]
                or any(char in path for char in '<>"|')
                or any(part in {".", ".."} for part in re.split(r"[\\/]", path[3:]))):
            raise ValueError("Invalid approval path")
    elif (not path.startswith("/") or path.startswith("//")
          or any(part in {"", ".", ".."} for part in path[1:].split("/"))):
        raise ValueError("Invalid approval path")
    return _approval_path_key(path, platform)


def _policy(raw, now, host_approvals=_NO_HOST_APPROVALS, platform="linux"):
    """Validate central and protected host declarations using one approval model.

    Legacy central approvals retain their limited assignment semantics. Targeted
    approvals select exact finding codes; neither source can supply a severity
    or approve scan-wide failures. Local administrative configuration is trusted
    like other agent facts, not claimed to be cryptographic attestation.
    """
    raw = _mapping(raw, "parameters")
    result = dict(DEFAULT_PARAMETERS)
    result.update(raw)
    for key, low, high in (
        ("max_age", 60, 604800), ("minimum_rsa_bits", 2048, 16384),
        ("expiry_warning_days", 0, 3650), ("expiry_critical_days", 0, 3650),
        ("max_details", 1, 200),
    ):
        _integer(result[key], key, high)
        if result[key] < low:
            raise ValueError("Invalid " + key)
    if result["expiry_critical_days"] > result["expiry_warning_days"]:
        raise ValueError("Invalid expiry thresholds")
    _boolean(result["warn_unassigned_public"], "public certificate policy")
    approved = {}
    scoped = {}
    expired = []
    required = {"path", "sha256", "owner", "reason", "expires", "finding_codes"}
    for source, entries in (
        ("check rule", result["approved_files"]),
        ("Bakery/host configuration", [] if host_approvals is _NO_HOST_APPROVALS else host_approvals),
    ):
        seen = set()
        for raw_entry in _list(entries, "approvals", 1000):
            entry = _mapping(raw_entry, "approval")
            targeted = "finding_codes" in entry
            if source != "check rule" and not targeted:
                raise ValueError("Host approval must select finding codes")
            if targeted:
                permitted = required | ({"allow_ca_key", "allow_duplicate"} if source == "check rule" else set())
                if not required <= set(entry) or set(entry) - permitted:
                    raise ValueError("Invalid targeted approval fields")
            else:
                legacy_required = required - {"finding_codes"}
                if (not legacy_required <= set(entry)
                        or set(entry) - (legacy_required | {"allow_ca_key", "allow_duplicate"})):
                    raise ValueError("Invalid legacy approval fields")
            path = _string(entry.get("path"), "approval path", empty=False)
            if not (path.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path)):
                raise ValueError("Approval path must be absolute")
            path_key = _scoped_approval_path(path, platform) if targeted else path
            digest = _fingerprint(entry.get("sha256"))
            for key in ("owner", "reason"):
                text = _string(entry.get(key), "approval " + key, 512, empty=False)
                if not text.strip() or any(ord(char) < 32 or ord(char) == 127 for char in text):
                    raise ValueError("Invalid approval " + key)
            expires = _string(entry.get("expires"), "approval expiry", 10, empty=False)
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires):
                raise ValueError("Invalid approval expiry")
            until = datetime.strptime(expires, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + 86400
            for key in ("allow_ca_key", "allow_duplicate"):
                _boolean(entry.get(key, False), key)
            identity = (path_key, digest)
            if identity in seen:
                raise ValueError("Duplicate approval")
            seen.add(identity)
            codes = []
            if targeted:
                codes = _list(entry["finding_codes"], "finding codes", len(FINDING_CODES))
                if (not codes or any(not isinstance(code, str) or code not in FINDING_CODES for code in codes)
                        or len(set(codes)) != len(codes)):
                    raise ValueError("Invalid finding codes")
            normalized = {**entry, "sha256": digest, "until": until, "source": source}
            if until <= now:
                expired.append(path)
            elif targeted:
                for code in codes:
                    # Equivalent declarations from the two sources count once.
                    # Prefer central accountability text when both match.
                    scoped.setdefault((*identity, code), normalized)
            else:
                approved[identity] = normalized
    result["approvals"] = approved
    result["finding_approvals"] = scoped
    result["expired_approvals"] = list(dict.fromkeys(expired))
    return result


def _finding_approval(record, code, policy, platform):
    """Accept only a current whole-file identity and the explicitly selected code."""
    if not record["sha256"]:
        return None
    return policy["finding_approvals"].get(
        (_approval_path_key(record["path"], platform), record["sha256"], code))


def _accepted_file_health(section, policy):
    """Account for exact accepted file assessments without masking traversal gaps.

    A fully hashed false positive may accept its own parser/permission finding.
    Unreadable/changed files have no valid digest. Global errors, missing error
    records, deadlines and limits are never inferred to be accepted.
    """
    platform = section["platform"]
    by_path = {_approval_path_key(record["path"], platform): record for record in section["files"]}
    accepted = set()
    unresolved = False
    for record in section["files"]:
        for active, code in ((bool(record["error"]), "inspection_failed"),
                             (record["permissions"] == "unknown", "permissions_unknown")):
            if active:
                if ((code != "inspection_failed" or record["error"] in FILE_ASSESSMENT_ERRORS)
                        and _finding_approval(record, code, policy, platform)):
                    accepted.add((record["path"], code))
                else:
                    unresolved = True
    ignored_errors = 0
    for error in section["scan"]["errors"]:
        record = by_path.get(_approval_path_key(error["path"], platform))
        if record is None or not record["sha256"]:
            continue
        if error["code"] == record["error"] and (record["path"], "inspection_failed") in accepted:
            ignored_errors += 1
        elif error["code"] in {"acl_unavailable", "parent_acl_unavailable"} and (
                record["path"], "permissions_unknown") in accepted:
            ignored_errors += 1
    return accepted, ignored_errors, unresolved


def _coverage(section, policy, now):
    """Compute independent scan health without suppressing already observed findings."""
    reasons = []
    scan = section["scan"]
    age = now - section["observed_at"]
    stale = age > policy["max_age"] or age < -300
    if stale:
        reasons.append("report is stale or its timestamp is in the future")
    if not scan["roots"]:
        reasons.append("no scan roots")
    accepted, ignored_errors, unresolved = _accepted_file_health(section, policy)
    only_accepted_file_errors = (
        ignored_errors > 0 and ignored_errors == scan["error_count"] == len(scan["errors"])
        and not scan["limit_reached"] and not unresolved
    )
    if not scan["complete"] and not only_accepted_file_errors:
        reasons.append("collector marked the scan incomplete")
    if scan["limit_reached"]:
        reasons.append("scan resource limit reached")
    remaining_errors = scan["error_count"] - ignored_errors
    if remaining_errors:
        reasons.append("%d unaccepted scan errors" % remaining_errors)
    if scan["candidate_files"] != len(section["files"]):
        reasons.append("candidate records are incomplete")
    if unresolved:
        reasons.append("candidate inspection or permissions unresolved")
    return reasons, stale, max(0, age)


def _sensitive(record):
    """Treat ambiguous containers as sensitive until their contents are established."""
    return record["private_key"] is True or record["kind"] in {
        "private_key", "encrypted_private_key", "container_private", "container_unknown",
    }


def _findings(section, policy, now):
    """Evaluate file exposure, unassigned material, duplicates and operational validity."""
    findings = []
    approvals = policy["approvals"]
    duplicates = defaultdict(list)

    def add(state, code, path, message):
        findings.append({"state": state, "code": code, "path": path, "message": message})

    for path in policy["expired_approvals"]:
        add(1, "approval_expired", path, "exact-file approval has expired")
    for record in section["files"]:
        path = record["path"]
        kind = record["kind"]
        sensitive = _sensitive(record)
        approval = approvals.get((path, record["sha256"])) if record["sha256"] else None
        declared = bool(record["references"])
        if sensitive:
            if record["sha256"]:
                duplicates["file:" + record["sha256"]].append(record)
            for digest in set(record["key_fingerprints"]):
                duplicates["key:" + digest].append(record)
            if record["permissions"] == "exposed":
                add(2, "key_exposure", path, "sensitive file is accessible to an unapproved identity")
        if record["writable"]:
            add(2, "file_replaceable", path, "file or parent directory permits unapproved modification/replacement")
        if record["permissions"] == "unknown":
            add(1, "permissions_unknown", path, "permission assessment is incomplete")
        if record["error"]:
            add(1, "inspection_failed", path, "candidate could not be fully inspected: " + record["error"])
        if kind == "private_key" and not approval and not declared:
            if record["encrypted"] is False:
                add(2, "unassigned_private_key", path, "private key is accessible without a supplied password; no declared file use or valid exact-file approval")
            else:
                add(2, "private_key_protection_unknown", path,
                    "private key protection is unknown; no declared file use or valid exact-file approval")
        elif kind == "encrypted_private_key" and not approval and not declared:
            add(1, "unassigned_encrypted_key", path, "encrypted private key has no declared file use or valid exact-file approval")
        elif kind == "container_private" and not approval:
            add(2, "unapproved_key_container", path, "private-key container opens without a supplied password; exact-file approval required")
        elif kind == "container_unknown" and not approval:
            add(1, "container_unknown", path, "container contents/protection are unverified; store matches do not approve file copies")
        elif kind == "unparsed_certificate":
            add(1, "unparsed_candidate", path, "certificate-like file was not identified reliably")
        elif kind == "public_certificate" and not declared and not approval and not record["installed_match"]:
            if policy["warn_unassigned_public"]:
                add(1, "unassigned_public_certificate", path, "public certificate has no match in examined stores or declared use")
        # A chain CA certificate next to a leaf key is not proof of a CA key.
        ca_key = record["is_ca_key"] is True or any(
            cert.get("is_ca") is True and cert.get("key_fingerprint") in record["key_fingerprints"]
            for cert in record["certificates"]
        )
        if ca_key and not (approval and approval.get("allow_ca_key", False)):
            add(2, "ca_private_key", path, "matching CA private key requires an explicit CA-role approval")
        for cert in record["certificates"]:
            if not (sensitive or declared or approval):
                continue
            algorithm = cert.get("key_type", "").upper()
            bits = cert.get("key_bits", 0)
            weak = (algorithm == "RSA" and 0 < bits < policy["minimum_rsa_bits"]) or (
                algorithm in {"EC", "ECDSA"} and 0 < bits < 224
            ) or algorithm == "DSA"
            if weak or cert.get("signature_hash", "").lower().replace("-", "") in {"sha1", "md5", "md2"}:
                add(1, "weak_certificate_crypto", path, "certificate uses legacy key/signature parameters")
            if declared:
                days = (cert["not_after"] - now) / 86400
                if cert["not_before"] > now:
                    add(2, "certificate_not_yet_valid", path, "declared certificate is not yet valid")
                if days < 0:
                    add(2, "certificate_expired", path, "declared certificate is expired; key risk remains independent")
                elif days <= policy["expiry_critical_days"]:
                    add(2, "certificate_expiry", path, "declared certificate expires in %.1f days" % days)
                elif days <= policy["expiry_warning_days"]:
                    add(1, "certificate_expiry", path, "declared certificate expires in %.1f days" % days)
    emitted = set()
    for records in duplicates.values():
        members = {x["path"]: x for x in records}
        if len(members) < 2:
            continue
        for path, record in members.items():
            approval = approvals.get((path, record["sha256"])) if record["sha256"] else None
            if approval and approval.get("allow_duplicate", False):
                continue
            if path not in emitted:
                add(1, "duplicate_key_material", path, "same key/file material appears at multiple scanned paths")
                emitted.add(path)
    by_path = {record["path"]: record for record in section["files"]}
    for finding in findings:
        record = by_path.get(finding["path"])
        if record:
            acceptance = _finding_approval(record, finding["code"], policy, section["platform"])
            if acceptance:
                finding["accepted"] = acceptance
    return findings


def _material_class(record):
    """Distinguish public-only evidence from proven or unknown key protection."""
    if record["private_key"] is True:
        if record["encrypted"] is True:
            return "encrypted_key"
        if record["encrypted"] is False:
            return "unprotected_key"
        return "unknown_protection"
    if record["kind"] == "public_certificate" and not record["error"]:
        return "certificate_only"
    return "unresolved"


def _material_description(record):
    """Describe observed file contents without inferring an absent separate key."""
    labels = {
        "certificate_only": "public certificate(s); no private key identified in this file",
        "encrypted_key": "encrypted private key; password strength is not assessed",
        "unprotected_key": "private key accessible without a supplied password",
        "unknown_protection": "private key identified; encryption/protection is unknown",
        "unresolved": "contents/protection unresolved",
    }
    label = labels[_material_class(record)]
    if record["error"]:
        label += "; incomplete inspection: " + record["error"]
    label += "; found by " + ", ".join(record.get("discovery_sources", ["filesystem"]))
    return label


def discover_certificate_hygiene(section):
    """Keep both aggregate services present even on an initial collection failure."""
    yield Service()


def check_certificate_hygiene_scan(params, section):
    """Report fresh, complete declared coverage independently from security findings."""
    if not section or "error" in section:
        yield Result(state=State.UNKNOWN, summary="No valid certificate-file scan report")
        return
    now = time.time()
    policy_error = False
    try:
        policy = _policy(params, now, section.get("approved_files", []), section["platform"])
    except (ValueError, TypeError, OverflowError):
        policy_error = True
        policy = _policy(dict(DEFAULT_PARAMETERS), now)
    reasons, stale, age = _coverage(section, policy, now)
    if policy_error:
        reasons.append("invalid policy; approvals disabled")
    scan = section["scan"]
    state = State.CRIT if stale else State.UNKNOWN if reasons else State.OK
    accepted_health, ignored_errors, _unresolved = _accepted_file_health(section, policy)
    summary = "; ".join(reasons) if reasons else (
        "Declared scope traversed; %d accepted file assessment findings" % len(accepted_health)
        if accepted_health else "Declared scan scope completed")
    summary += "; %d files examined, %d candidates, age %.0fs" % (scan["scanned_files"], len(section["files"]), age)
    details = [
        "Platform: %s; collector: %s" % (section["platform"], _display(section["collector_version"])),
        "Roots: " + ", ".join(_display(x) for x in scan["roots"]),
        "Excluded: " + ", ".join(_display(x) for x in scan["excluded_paths"]),
        "Content sniff: %d bytes/file; candidate size limit: %d bytes; skipped files: %d" %
        (scan["content_scan_bytes"], scan["max_file_size"], scan["skipped_files"]),
        "Completion covers the declared regular-file scope, not archives, offline disks or arbitrary embedded secrets.",
    ]
    if accepted_health:
        details.append("%d exact-file assessment findings accepted; %d corresponding raw scan errors retained for audit. "
                       "See Certificate file security for owner, reason and expiry." %
                       (len(accepted_health), ignored_errors))
    if "limits" in scan:
        limits = scan["limits"]
        details.append("Effective budgets: %d seconds; %d files; %d candidates; %d bytes read budget" %
                       (limits["max_seconds"], limits["max_files"], limits["max_candidates"], limits["max_read_bytes"]))
    details.append("Read volume: %d bytes" % scan["total_read_bytes"])
    if "index" in scan:
        index = scan["index"]
        details.append("Filename index: %s (%s); %d hints, %d inspected. Advisory priority only; full filesystem traversal remains required." %
                       (index["provider"], index["status"], index["candidates"], index["inspected"]))
    details += [_display(x["code"]) + ": " + _display(x["path"]) for x in scan["errors"][:policy["max_details"]]]
    yield Result(state=state, summary=summary, details="\n".join(details))
    yield Metric("certificate_scan_age", age)
    yield Metric("certificate_scan_duration", scan["duration_seconds"])
    yield Metric("certificate_scanned_files", scan["scanned_files"])
    yield Metric("certificate_scan_errors", scan["error_count"])
    yield Metric("certificate_candidate_files", len(section["files"]))
    yield Metric("certificate_scan_read_bytes", scan["total_read_bytes"])


def check_certificate_hygiene_findings(params, section):
    """Keep confirmed CRIT findings visible even when collection health is UNKNOWN."""
    if not section or "error" in section:
        yield Result(state=State.UNKNOWN, summary="No valid certificate-file security report")
        return
    now = time.time()
    policy_error = False
    try:
        policy = _policy(params, now, section.get("approved_files", []), section["platform"])
    except (ValueError, TypeError, OverflowError):
        policy_error = True
        policy = _policy(dict(DEFAULT_PARAMETERS), now)
    findings = _findings(section, policy, now)
    reasons, stale, _age = _coverage(section, policy, now)
    if policy_error:
        reasons.append("invalid policy; approvals disabled")
    active = [item for item in findings if "accepted" not in item]
    accepted = [item for item in findings if "accepted" in item]
    critical = sum(x["state"] == 2 for x in active)
    warnings = sum(x["state"] == 1 for x in active)
    state = State.CRIT if critical else State.UNKNOWN if reasons else State.WARN if warnings else State.OK
    summary = "%d critical and %d warning findings across %d candidates" % (critical, warnings, len(section["files"]))
    if accepted:
        summary += "; %d accepted findings" % len(accepted)
    if reasons:
        summary += "; coverage incomplete" + (" or stale" if stale else "")
    if policy_error:
        summary += "; invalid policy"
    active.sort(key=lambda x: (-x["state"], x["path"], x["code"]))
    accepted.sort(key=lambda x: (-x["state"], x["path"], x["code"]))
    by_path = {record["path"]: record for record in section["files"]}
    shown_findings = (active + accepted)[:policy["max_details"]]
    details = []
    for item in shown_findings:
        original = "CRIT" if item["state"] == 2 else "WARN"
        status = "ACCEPTED; original " + original if "accepted" in item else original
        line = "[%s] %s: %s — %s" % (
            status, item["code"], _display(item["path"]), _display(item["message"], 600))
        record = by_path.get(item["path"])
        if record:
            line += "; found by " + ", ".join(record["discovery_sources"])
            if record["sha256"]:
                line += "; SHA-256=" + record["sha256"]
        if "accepted" in item:
            entry = item["accepted"]
            line += "; accepted via %s; owner=%s; reason=%s; valid through %s UTC" % (
                entry["source"], _display(entry["owner"], 512), _display(entry["reason"], 512), entry["expires"])
        details.append(line)
    if len(findings) > policy["max_details"]:
        details.append("%d further findings; increase detail limit or inspect host metadata." % (len(findings) - policy["max_details"]))
    if not active:
        details.append("No unaccepted policy findings in the observed scope. This is not a claim that the entire host contains no key material.")
    material = {name: 0 for name in ("certificate_only", "unprotected_key", "encrypted_key", "unknown_protection", "unresolved")}
    for record in section["files"]:
        material[_material_class(record)] += 1
    details.append("Material: %d certificate-only files; %d keys without a supplied password; %d encrypted keys; %d keys with unknown protection; %d unresolved files" %
                   tuple(material[name] for name in material))
    shown_paths = {item["path"] for item in shown_findings}
    inventory = sorted((record for record in section["files"] if record["path"] not in shown_paths),
                       key=lambda record: (not _sensitive(record), record["path"]))
    remaining_details = max(0, policy["max_details"] - len(shown_findings))
    details.extend("File: %s — %s" % (_display(record["path"]), _display(_material_description(record), 600))
                   for record in inventory[:remaining_details])
    if len(inventory) > remaining_details:
        details.append("%d additional file classifications omitted by the detail limit." % (len(inventory) - remaining_details))
    details.extend("Coverage: " + reason for reason in reasons)
    yield Result(state=state, summary=summary, details="\n".join(details))
    yield Metric("certificate_critical_findings", critical)
    yield Metric("certificate_warning_findings", warnings)
    yield Metric("certificate_accepted_findings", len(accepted))
    yield Metric("certificate_sensitive_files", sum(_sensitive(x) for x in section["files"]))
    for name, count in material.items():
        yield Metric("certificate_material_" + name, count)


agent_section_certificate_hygiene = AgentSection(
    name="certificate_hygiene", parse_function=parse_certificate_hygiene,
)

check_plugin_certificate_hygiene_scan = CheckPlugin(
    name="certificate_hygiene_scan", sections=["certificate_hygiene"],
    service_name="Certificate file scan", discovery_function=discover_certificate_hygiene,
    check_function=check_certificate_hygiene_scan, check_ruleset_name="certificate_hygiene",
    check_default_parameters=DEFAULT_PARAMETERS,
)

check_plugin_certificate_hygiene_findings = CheckPlugin(
    name="certificate_hygiene_findings", sections=["certificate_hygiene"],
    service_name="Certificate file security", discovery_function=discover_certificate_hygiene,
    check_function=check_certificate_hygiene_findings, check_ruleset_name="certificate_hygiene",
    check_default_parameters=DEFAULT_PARAMETERS,
)
