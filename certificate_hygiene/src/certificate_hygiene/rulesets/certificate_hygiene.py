"""Configure certificate-file policy and exact, expiring exception records.

Collection scope belongs to the protected host configuration. These rules
decide severity centrally; an installed certificate never approves an exported
private-key container. Targeted acceptances name exact finding codes; legacy
assignment approvals keep their narrower behavior. Scan-wide failures remain active.
"""
from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import (
    BooleanChoice, DefaultValue, DictElement, Dictionary, Integer, List,
    MultipleChoice, MultipleChoiceElement, String,
)
from cmk.rulesets.v1.form_specs.validators import LengthInRange, NumberInRange
from cmk.rulesets.v1.rule_specs import CheckParameters, HostCondition, Topic


def _text(title: str, explanation: str, maximum: int = 512) -> String:
    """Bound required policy text; semantic checks also run in the check."""
    return String(
        title=Title(title), help_text=Help(explanation),
        custom_validate=(LengthInRange(min_value=1, max_value=maximum),),
    )


def _integer(title: str, default: int, minimum: int, maximum: int) -> Integer:
    """Keep GUI input bounds identical to the monitoring policy validator."""
    return Integer(
        title=Title(title), prefill=DefaultValue(default),
        custom_validate=(NumberInRange(min_value=minimum, max_value=maximum),),
    )


def _approval() -> Dictionary:
    """Require a content-bound, accountable exception with finite validity."""
    return Dictionary(elements={
        "path": DictElement(required=True, parameter_form=_text(
            "Exact absolute path", "Exact collector path, no wildcard or directory approval. Targeted Windows approvals ignore ASCII letter case; preserve non-ASCII spelling exactly. Legacy approvals preserve exact spelling.", 4096)),
        "sha256": DictElement(required=True, parameter_form=_text(
            "SHA-256 of the entire file", "64 hexadecimal characters. Content replacement invalidates this approval.", 64)),
        "expires": DictElement(required=True, parameter_form=_text(
            "Expiry date (YYYY-MM-DD)", "Valid through the end of this UTC date; expired approvals are reported.", 10)),
        "owner": DictElement(required=True, parameter_form=_text(
            "Responsible owner", "Team or role responsible for reviewing and renewing this exception.")),
        "reason": DictElement(required=True, parameter_form=_text(
            "Business purpose", "Explain why this exact file must remain on this particular host.")),
        "finding_codes": DictElement(parameter_form=MultipleChoice(
            title=Title("Accept only selected finding codes"),
            help_text=Help(
                "Select at least one exact code to accept individual findings. With this option selected, "
                "legacy CA/duplicate switches have no effect and no assignment finding is accepted implicitly. "
                "Accepted findings remain visible with owner, reason and expiry. Whole-file hash changes, "
                "other paths, other codes and scan-wide failures are not accepted. "
                "Leave unchecked only to preserve the limited legacy assignment approval behavior."
            ),
            elements=tuple(MultipleChoiceElement(name=code, title=Title(label)) for code, label in (
                ("key_exposure", "Sensitive file accessible to an unapproved identity"),
                ("file_replaceable", "File or parent permits unapproved modification"),
                ("permissions_unknown", "File permission assessment unresolved"),
                ("inspection_failed", "Inspection of this fully hashed file unresolved"),
                ("unassigned_private_key", "Private key without declared use"),
                ("private_key_protection_unknown", "Unassigned private key with unknown protection"),
                ("unassigned_encrypted_key", "Encrypted private key without declared use"),
                ("unapproved_key_container", "Key container accessible without a supplied password"),
                ("container_unknown", "Container contents/protection unresolved"),
                ("unparsed_candidate", "Certificate-like file not reliably identified"),
                ("unassigned_public_certificate", "Public certificate without declared use/store match"),
                ("ca_private_key", "Matching CA private key"),
                ("weak_certificate_crypto", "Legacy certificate key/signature parameters"),
                ("certificate_not_yet_valid", "Declared certificate not yet valid"),
                ("certificate_expired", "Declared certificate expired"),
                ("certificate_expiry", "Declared certificate near expiry"),
                ("duplicate_key_material", "Duplicate key/file material at this path"),
            )),
            custom_validate=(LengthInRange(min_value=1, max_value=17),),
        )),
        "allow_ca_key": DictElement(parameter_form=BooleanChoice(
            title=Title("Legacy approval: permit a matching CA private key"),
            prefill=DefaultValue(False),
            help_text=Help("Applies only when finding codes are unchecked. File exposure and replacement remain critical."))),
        "allow_duplicate": DictElement(parameter_form=BooleanChoice(
            title=Title("Legacy approval: permit this duplicate copy"),
            prefill=DefaultValue(False),
            help_text=Help("Applies only when finding codes are unchecked. Other copies remain visible."))),
    })


def _form() -> Dictionary:
    """Expose operational thresholds without allowing a blanket key allowlist."""
    return Dictionary(elements={
        "max_age": DictElement(parameter_form=_integer("Maximum report age (seconds)", 93600, 60, 604800)),
        "minimum_rsa_bits": DictElement(parameter_form=_integer("Minimum RSA certificate key size", 2048, 2048, 16384)),
        "expiry_warning_days": DictElement(parameter_form=_integer("Declared certificate expiry warning (days)", 30, 0, 3650)),
        "expiry_critical_days": DictElement(parameter_form=_integer("Declared certificate expiry critical (days)", 7, 0, 3650)),
        "warn_unassigned_public": DictElement(parameter_form=BooleanChoice(
            title=Title("Warn about unassigned public certificates"),
            prefill=DefaultValue(False),
            help_text=Help("Public certificates alone are not secret. Enable only if inventory policy requires an assignment."))),
        "max_details": DictElement(parameter_form=_integer("Maximum displayed findings", 40, 1, 200)),
        "approved_files": DictElement(parameter_form=List(
            title=Title("Exact-file approvals"),
            element_template=_approval(),
            # Checkmk 2.4's legacy adapter treats any explicit minimum,
            # including zero, as allow_empty=False. Keep the safe empty default.
            custom_validate=(LengthInRange(max_value=1000),),
            help_text=Help("Use host conditions narrowly. Targeted approvals accept only the selected finding codes "
                           "for this exact path and whole-file hash. A fully hashed false positive may accept its own "
                           "inspection or permission assessment; missing files, traversal gaps, scan limits and stale "
                           "reports remain active. Without selected codes, legacy assignment/container and optional "
                           "CA/duplicate semantics are retained. The Bakery offers the same targeted model for "
                           "protected host configuration; the check always makes the final decision."))),
    })


rule_spec_certificate_hygiene = CheckParameters(
    name="certificate_hygiene",
    title=Title("Certificate file hygiene"),
    topic=Topic.APPLICATIONS,
    parameter_form=_form,
    condition=HostCondition(),
)
