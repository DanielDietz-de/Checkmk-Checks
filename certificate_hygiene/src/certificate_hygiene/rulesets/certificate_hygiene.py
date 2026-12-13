"""Configure certificate-file policy and exact, expiring exception records.

Collection scope belongs to the protected host configuration. These rules
decide severity centrally; an installed certificate never approves an exported
private-key container. Exceptions cannot bypass exposed permissions or expiry.
"""
from cmk.rulesets.v1 import Help, Title
from cmk.rulesets.v1.form_specs import BooleanChoice, DefaultValue, DictElement, Dictionary, Integer, List, String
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
            "Exact absolute path", "Literal collector path, including case. No wildcard or directory approval.", 4096)),
        "sha256": DictElement(required=True, parameter_form=_text(
            "SHA-256 of the entire file", "64 hexadecimal characters. Content replacement invalidates this approval.", 64)),
        "expires": DictElement(required=True, parameter_form=_text(
            "Expiry date (YYYY-MM-DD)", "Valid through the end of this UTC date; expired approvals are reported.", 10)),
        "owner": DictElement(required=True, parameter_form=_text(
            "Responsible owner", "Team or role responsible for reviewing and renewing this exception.")),
        "reason": DictElement(required=True, parameter_form=_text(
            "Business purpose", "Explain why this exact file must remain on this particular host.")),
        "allow_ca_key": DictElement(parameter_form=BooleanChoice(
            title=Title("Permit a matching CA private key"),
            prefill=DefaultValue(False),
            help_text=Help("Only for an approved CA role. File exposure and replacement remain critical."))),
        "allow_duplicate": DictElement(parameter_form=BooleanChoice(
            title=Title("Permit this duplicate copy"),
            prefill=DefaultValue(False),
            help_text=Help("An exception applies only to this path and file digest; other copies remain visible."))),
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
            help_text=Help("Use host conditions narrowly. An approval suppresses only assignment/container findings "
                           "and the explicitly selected CA/duplicate finding. It never suppresses unsafe permissions, "
                           "inspection failures, scan gaps, weak certificate parameters or declared certificate expiry."))),
    })


rule_spec_certificate_hygiene = CheckParameters(
    name="certificate_hygiene",
    title=Title("Certificate file hygiene"),
    topic=Topic.APPLICATIONS,
    parameter_form=_form,
    condition=HostCondition(),
)
