"""What no tool may read or change in Odoo, whatever the assistant asks.

Named ``guards`` so it is not confused with the per-call ``open_connectors.policy``.
"""

from __future__ import annotations

import re
from typing import Any

from open_connectors.apps.odoo.client import OdooAPIError

READ_CONTEXT_KEYS = frozenset({"lang", "tz", "allowed_company_ids"})
_LANG = re.compile(r"[A-Za-z]{2,3}(_[A-Za-z0-9]{2,8})?")
_TZ = re.compile(r"[A-Za-z0-9_+\-/]{1,64}")


SAFE_MUTATION_CONTEXT: dict[str, Any] = {
    # Prevent routine saves from creating follower subscriptions, chatter
    # tracking messages, or email notifications as side effects.
    "tracking_disable": True,
    "mail_create_nosubscribe": True,
    "mail_create_nolog": True,
    "mail_notrack": True,
    "mail_auto_subscribe_no_notify": True,
    "mail_notify_force_send": False,
    "send_email": False,
}

BLOCKED_MODELS = {
    "base.automation",
    "calendar.event",
    "ir.actions.server",
    "ir.cron",
    "mail.compose.message",
    "mail.followers",
    "mail.mail",
    "mail.message",
    "mail.template",
    "mailing.mailing",
    "res.groups",
    "res.users",
    "sms.sms",
    "sms.template",
}

BLOCKED_MODEL_PREFIXES = (
    "account.edi",
    "auth.",
    "base.",
    "bus.",
    "discuss.",
    "iap.",
    "ir.",
    "mail.",
    "mailing.",
    "payment.",
    "fetchmail.",
    "res.config",
    "res.groups",
    "res.users",
    "auth_",
    "change.password",
    "social.",
    "whatsapp.",
)

BLOCKED_FIELDS = {
    "access_token",
    "active",
    "email_template_id",
    "is_published",
    "message_follower_ids",
    "message_ids",
    "message_partner_ids",
    "partner_ids",
    "peppol_message_uuid",
    "publish_date",
    "privacy_visibility",
    "probability",
    "receipt_reminder_email",
    "reminder_date_before_receipt",
    "sending_data",
    "signature",
    "signup_expiration",
    "signup_token",
    "signup_type",
    "state",
    "autopost_bills",
    "website_id",
    "website_published",
}

BLOCKED_FIELD_PREFIXES = (
    "activity_",
    "alias_",
    "message_",
)

BLOCKED_FIELD_FRAGMENTS = ("password", "secret", "token", "api_key")

MODEL_BLOCKED_FIELDS: dict[str, frozenset[str]] = {
    "crm.lead": frozenset({"stage_id", "probability"}),
    "project.task": frozenset({"email_cc", "parent_id", "project_id"}),
}

ALLOWED_RELATION_COMMANDS = {0, 1, 4, 5, 6}


def _blocked_model(model: str) -> bool:
    return model in BLOCKED_MODELS or model.startswith(BLOCKED_MODEL_PREFIXES)


def _field_base(field_name: str) -> str:
    return field_name.split(":", 1)[0]


def _blocked_field(field_name: str) -> bool:
    base = _field_base(field_name)
    if not base or "." in base:
        return True
    lowered = base.casefold()
    return (
        base in BLOCKED_FIELDS
        or base.startswith(BLOCKED_FIELD_PREFIXES)
        or any(fragment in lowered for fragment in BLOCKED_FIELD_FRAGMENTS)
    )


def require_readable_model(model: str) -> None:
    """The same models the write guard refuses are refused on read."""
    if _blocked_model(model):
        raise OdooAPIError(f"Model '{model}' is blocked from MCP reads.")


def require_readable_fields(fields: list[str] | None) -> None:
    """The same fields the write guard refuses are refused on read."""
    for field_name in fields or []:
        if _blocked_field(field_name):
            raise OdooAPIError(f"Field '{field_name}' is blocked from MCP reads.")


def read_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Only language, time zone and company ids. Anything else is refused."""
    if context is None:
        return {}
    if not isinstance(context, dict):
        raise OdooAPIError("context must be an object.")
    extra = set(context) - READ_CONTEXT_KEYS
    if extra:
        allowed = ", ".join(sorted(READ_CONTEXT_KEYS))
        raise OdooAPIError(f"context may only set {allowed}.")
    kept: dict[str, Any] = {}
    if "lang" in context:
        lang = context["lang"]
        if not isinstance(lang, str) or not _LANG.fullmatch(lang):
            raise OdooAPIError("context.lang is not a language code.")
        kept["lang"] = lang
    if "tz" in context:
        tz = context["tz"]
        if not isinstance(tz, str) or not _TZ.fullmatch(tz):
            raise OdooAPIError("context.tz is not a time zone name.")
        kept["tz"] = tz
    if "allowed_company_ids" in context:
        ids = context["allowed_company_ids"]
        if (not isinstance(ids, list) or len(ids) > 50
                or not all(isinstance(item, int) and not isinstance(item, bool) and item > 0 for item in ids)):
            raise OdooAPIError("context.allowed_company_ids must be a short list of company ids.")
        kept["allowed_company_ids"] = ids
    return kept


def require_mutable_model(model: str, mutable_models: set[str]) -> None:
    """Reject communication, system, or non-configured mutation targets."""
    if _blocked_model(model):
        raise OdooAPIError(f"Model '{model}' is blocked from MCP mutations.")
    if "*" not in mutable_models and model not in mutable_models:
        allowed = ", ".join(sorted(mutable_models))
        raise OdooAPIError(f"Model '{model}' is not mutable. Mutable models: {allowed}")


def validate_values(values: dict[str, Any], *, model: str = "") -> None:
    """Reject fields and relational commands that can bypass safe tools."""
    if not values:
        raise OdooAPIError("At least one field value is required.")

    for field_name, value in values.items():
        if not field_name or not field_name.replace("_", "").isalnum():
            raise OdooAPIError(f"Invalid Odoo field name '{field_name}'.")
        if _blocked_field(field_name) or field_name in MODEL_BLOCKED_FIELDS.get(model, frozenset()):
            raise OdooAPIError(
                f"Field '{field_name}' is blocked from generic saves; use a dedicated safe tool."
            )
        _validate_relation_commands(field_name, value)
        _validate_properties(field_name, value)


def _validate_relation_commands(field_name: str, value: Any) -> None:
    if not isinstance(value, list):
        return

    for item in value:
        if not isinstance(item, (list, tuple)) or not item:
            continue
        opcode = item[0]
        if type(opcode) is not int:
            raise OdooAPIError(
                f"Field '{field_name}' has a relation command whose opcode is not a plain integer."
            )
        if opcode not in ALLOWED_RELATION_COMMANDS:
            raise OdooAPIError(
                f"Field '{field_name}' uses blocked relation command {opcode}; "
                "record deletion and implicit unlinking are not exposed."
            )
        if opcode in {0, 1} and len(item) >= 3 and isinstance(item[2], dict):
            validate_values(item[2])


def _validate_properties(field_name: str, value: Any) -> None:
    """Property values may change values, never their shared definitions."""
    if not isinstance(value, list):
        return
    for item in value:
        if not isinstance(item, dict):
            continue
        forbidden = sorted(key for key in item if key not in {"name", "value"})
        if forbidden:
            raise OdooAPIError(
                f"Field '{field_name}' has unsafe property keys: {', '.join(forbidden)}"
            )
