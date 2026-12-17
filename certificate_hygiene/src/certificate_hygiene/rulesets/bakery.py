"""Configure host-scoped Bakery deployment of certificate file hygiene collectors.

This public Rulesets API v1 form describes collection scope, resource budgets and
exact-file operator approvals. Optional fields preserve the selected resource
profile. The Bakery validates complete rules before creating protected JSON and
asynchronous agent artifacts; malformed saved values never expand the scan.
"""

from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import (
    BooleanChoice, DefaultValue, DictElement, Dictionary, Integer, List,
    MultipleChoice, MultipleChoiceElement,
    SingleChoice, SingleChoiceElement, String,
)
from cmk.rulesets.v1.form_specs.validators import LengthInRange, NumberInRange
from cmk.rulesets.v1.rule_specs import AgentConfig, Topic


def _integer(title: str, default: int, minimum: int, maximum: int, help_text: str) -> Integer:
    """Describe one bounded integer with units and an explicit override default."""
    return Integer(
        title=Title(title), help_text=Help(help_text), prefill=DefaultValue(default),
        custom_validate=(NumberInRange(min_value=minimum, max_value=maximum),),
    )


def _string(title: str, maximum: int) -> String:
    """Describe bounded nonempty literal text without wildcard interpretation."""
    return String(
        title=Title(title), custom_validate=(LengthInRange(min_value=1, max_value=maximum),),
    )


def _path_list(title: str, maximum_length: int, maximum_count: int, roots: bool = False) -> List:
    """Define literal path lists; omitted roots retain automatic filesystem discovery."""
    return List(
        title=Title(title),
        help_text=Help(
            "Absolute local paths only. Entries replace the default list. "
            "Paths match literally, including their subdirectories; wildcards are not expanded. "
            + ("Leave this option unchecked for automatic local roots." if roots
               else "An exclusion is an explicit coverage gap; it is not a file approval.")
        ),
        element_template=_string("Absolute path", maximum_length),
        custom_validate=(LengthInRange(min_value=1, max_value=maximum_count),) if roots
        else (LengthInRange(max_value=maximum_count),),
    )


def _known_usage(path_length: int) -> List:
    """Describe operator-declared use without claiming automatic binding analysis."""
    return List(
        title=Title("Known required files"),
        help_text=Help(
            "Declare the exact path and purpose of each required file. Include both a key and "
            "its separate certificate. This does not expand roots or override exclusions, "
            "approve key containers, or prove that a running service uses the file."
        ),
        element_template=Dictionary(elements={
            "path": DictElement(parameter_form=_string("Absolute file path", path_length), required=True),
            "purpose": DictElement(parameter_form=_string("Purpose", 160), required=True),
        }),
        custom_validate=(LengthInRange(max_value=1000),),
    )


_FINDING_CHOICES = (
    ("key_exposure", "Sensitive file readable by an untrusted identity"),
    ("file_replaceable", "File or parent directory permits replacement"),
    ("permissions_unknown", "Permission assessment incomplete"),
    ("inspection_failed", "Candidate inspection incomplete"),
    ("unassigned_private_key", "Unassigned private key without password protection"),
    ("private_key_protection_unknown", "Unassigned private key with unknown protection"),
    ("unassigned_encrypted_key", "Unassigned encrypted private key"),
    ("unapproved_key_container", "Private-key container opens without a supplied password"),
    ("container_unknown", "Container contents or protection unknown"),
    ("unparsed_candidate", "Certificate-like candidate not identified reliably"),
    ("unassigned_public_certificate", "Unassigned public certificate"),
    ("ca_private_key", "CA private key"),
    ("weak_certificate_crypto", "Legacy certificate key or signature parameters"),
    ("certificate_not_yet_valid", "Declared certificate not yet valid"),
    ("certificate_expired", "Declared certificate expired"),
    ("certificate_expiry", "Declared certificate near expiry"),
    ("duplicate_key_material", "Duplicate key or file material"),
)


def _approved_files(path_length: int) -> List:
    """Require content-bound, expiring acceptance of explicitly selected findings."""
    return List(
        title=Title("Accepted findings for exact files"),
        help_text=Help(
            "Use narrow host conditions. Each entry accepts only the selected finding codes "
            "for one exact path and whole-file SHA-256 until the end of the given UTC date. "
            "Changed content, other paths and unselected findings remain reportable. "
            "The collector retains every raw observation and forwards these operator approvals "
            "from its protected configuration for central evaluation and audit. Scan limits, "
            "missing reports and expired approvals cannot be accepted here."
        ),
        element_template=Dictionary(elements={
            "path": DictElement(required=True, parameter_form=String(
                title=Title("Exact absolute file path"),
                help_text=Help("Copy the reported path including case. No wildcards or directory entries."),
                custom_validate=(LengthInRange(min_value=1, max_value=path_length),),
            )),
            "sha256": DictElement(required=True, parameter_form=String(
                title=Title("SHA-256 of the entire file"),
                help_text=Help("64 hexadecimal characters. Replacing the content invalidates this approval."),
                custom_validate=(LengthInRange(min_value=64, max_value=64),),
            )),
            "owner": DictElement(required=True, parameter_form=_string("Responsible owner or team", 512)),
            "reason": DictElement(required=True, parameter_form=_string("Reason for accepting these findings", 512)),
            "expires": DictElement(required=True, parameter_form=String(
                title=Title("Expiry date (YYYY-MM-DD)"),
                help_text=Help("Valid through the end of this UTC date; expired approvals remain visible."),
                custom_validate=(LengthInRange(min_value=10, max_value=10),),
            )),
            "finding_codes": DictElement(required=True, parameter_form=MultipleChoice(
                title=Title("Accepted finding codes"),
                elements=tuple(MultipleChoiceElement(name=code, title=Title(title + " [" + code + "]"))
                               for code, title in _FINDING_CHOICES),
                custom_validate=(LengthInRange(min_value=1, max_value=len(_FINDING_CHOICES)),),
            )),
        }),
        custom_validate=(LengthInRange(max_value=1000),),
    )


def _platform_form(platform: str) -> Dictionary:
    """Build only the path and parser settings accepted by the selected collector."""
    linux = platform == "linux"
    path_length = 4096 if linux else 2048
    elements = {
        "roots": DictElement(parameter_form=_path_list(
            "Search roots", path_length, 64, roots=True,
        )),
        "excluded_paths": DictElement(parameter_form=_path_list(
            "Excluded paths", path_length, 256 if linux else 128,
        )),
        "known_used_files": DictElement(parameter_form=_known_usage(path_length)),
        "approved_files": DictElement(parameter_form=_approved_files(path_length)),
        "max_file_size": DictElement(parameter_form=_integer(
            "Maximum candidate file size in bytes", 2097152, 1024,
            8388608 if linux else 2097152,
            "Larger candidates remain unresolved. Default: 2 MiB. This bounds parsing memory and work.",
        )),
        "content_scan_bytes": DictElement(parameter_form=_integer(
            "Initial content inspection in bytes", 65536, 1024,
            1048576 if linux else 65536,
            "Prefix inspected in files without a recognized extension. Default: 64 KiB. "
            "A smaller value reduces reads but can miss material beyond the prefix; it must "
            "not exceed the candidate file size.",
        )),
    }
    if linux:
        elements["allowed_group_ids"] = DictElement(parameter_form=List(
            title=Title("Trusted POSIX group IDs"),
            help_text=Help(
                "Default: group 0 only. Review group membership before adding a service group. "
                "These identities affect permission assessment, not search scope or file approval."
            ),
            element_template=_integer("Group ID", 0, 0, 4294967295, "Numeric POSIX group ID."),
            custom_validate=(LengthInRange(max_value=64),),
        ))
    else:
        elements["trusted_sids"] = DictElement(parameter_form=List(
            title=Title("Additional trusted Windows SIDs"),
            help_text=Help(
                "SYSTEM, Administrators and TrustedInstaller remain trusted. Broad principals "
                "such as Everyone, Authenticated Users, Users and Guests are rejected. "
                "These entries affect conservative permission assessment, not file approval."
            ),
            element_template=_string("SID", 184),
            custom_validate=(LengthInRange(max_value=61),),
        ))
    return Dictionary(title=Title("Linux" if linux else "Windows"), elements=elements)


def _budgets() -> Dictionary:
    """Expose optional overrides without inserting standard values over a large profile."""
    return Dictionary(
        title=Title("Override resource profile"),
        help_text=Help(
            "Unchecked values inherit the selected profile. Increasing time alone does not "
            "increase the read budget. A limit reached remains an incomplete scan; scans do "
            "not resume from a saved cursor. The Windows timeout follows max_seconds plus 60 seconds."
        ),
        elements={
            "max_seconds": DictElement(parameter_form=_integer(
                "Scan time budget in seconds", 300, 1, 7200,
                "Cooperative collector deadline, maximum two hours. Blocking native I/O can "
                "outlast this deadline; the Windows agent supplies the external watchdog.",
            )),
            "max_files": DictElement(parameter_form=_integer(
                "Maximum visited files", 500000, 1, 10000000,
                "Also bounds traversal bookkeeping. A different limit may stop the scan earlier.",
            )),
            "max_candidates": DictElement(parameter_form=_integer(
                "Maximum candidate records", 1000, 1, 5000,
                "Maximum retained certificate/key file records. The 4 MiB report limit still applies.",
            )),
            "max_read_bytes": DictElement(parameter_form=_integer(
                "Maximum total file reads in bytes", 1073741824, 1024, 68719476736,
                "Standard: 1 GiB; large: 8 GiB; maximum: 64 GiB. This is I/O work, not allocated RAM.",
            )),
        },
    )


def _form() -> Dictionary:
    """Return the host-conditioned collector deployment and configuration rule."""
    return Dictionary(
        help_text=Help(
            "Deploy local read-only Linux and Windows collectors with generated protected JSON. "
            "Install the required Python/OpenSSL or PowerShell runtime separately. Services are "
            "discovered from the agent section; configure Checkmk periodic service discovery "
            "and activation separately. Configure precise, expiring finding approvals below for "
            "Linux or Windows, or in the Certificate file hygiene service parameter rule. "
            "Acceptances are centrally evaluated and do not remove raw file observations."
        ),
        elements={
            "enabled": DictElement(required=True, parameter_form=BooleanChoice(
                title=Title("Deploy the collector"), prefill=DefaultValue(True),
            )),
            "profile": DictElement(required=True, parameter_form=SingleChoice(
                title=Title("Resource profile"),
                help_text=Help(
                    "Select by host or server role after measuring the actual scan. Profiles "
                    "do not infer disk size or guarantee complete coverage."
                ),
                elements=(
                    SingleChoiceElement(name="standard", title=Title(
                        "Standard: 5 minutes, 1 GiB reads, 500000 files, 1000 candidates",
                    )),
                    SingleChoiceElement(name="large", title=Title(
                        "Large: 30 minutes, 8 GiB reads, 2000000 files, 5000 candidates",
                    )),
                ),
                prefill=DefaultValue("standard"),
            )),
            "interval": DictElement(required=True, parameter_form=_integer(
                "Asynchronous collection interval in seconds", 86400, 60, 86400,
                "Default and maximum: daily. Must exceed max_seconds plus 60 seconds. Also set the service "
                "max_age policy above the interval plus expected runtime and scheduling delay "
                "(default freshness: 26 hours). Never run a full scan on every monitoring request.",
            )),
            "budgets": DictElement(parameter_form=_budgets()),
            "use_index_hints": DictElement(parameter_form=BooleanChoice(
                title=Title("Use existing local search indexes as priority hints"),
                prefill=DefaultValue(False),
                help_text=Help(
                    "Optional bounded locate/plocate or Windows Search candidates are verified "
                    "against current files, scope and permissions. Indexes do not prove coverage, "
                    "replace traversal or suppress missing/unindexed files. No index is installed, "
                    "enabled or rebuilt.",
                ),
            )),
            "linux": DictElement(parameter_form=_platform_form("linux")),
            "windows": DictElement(parameter_form=_platform_form("windows")),
        },
    )


rule_spec_certificate_hygiene_bakery = AgentConfig(
    name="certificate_hygiene",
    title=Title("Certificate file hygiene collector (Linux, Windows)"),
    topic=Topic.APPLICATIONS,
    parameter_form=_form,
)
