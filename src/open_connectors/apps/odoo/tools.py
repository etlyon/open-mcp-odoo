"""Guarded Odoo tools using Odoo 19's External JSON-2 API, per connection.

How they are guarded:

- ``client`` resolves the calling connection's own server, database and API
  key on every call (``ConnectionOdooClient``), always through the guarded road;
- the person connects on the sign-in pages (address, key, "Allow?"), so there
  is no connect tool;
- keyed writes are journaled under (connection, tool, key);
- the policy middleware asks the person before destructive writes and money
  workflows, whatever the assistant shows.
"""

from __future__ import annotations

import base64
from contextvars import ContextVar
import json
import re
import logging
import os
from typing import Annotated, Any

import httpx
from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse

from open_connectors import identity
from open_connectors.journal import IdempotencyKey, run_keyed
from open_connectors.policy import AccountToolPolicy
from open_connectors.reminder import KeyExpiryReminder
from open_connectors.apps.odoo.client import ConnectionOdooClient, OdooAPIError, OdooClient
from open_connectors.apps.odoo.guards import (
    SAFE_MUTATION_CONTEXT,
    read_context,
    require_mutable_model,
    require_readable_fields,
    require_readable_model,
    validate_values,
)
from open_connectors.apps.odoo.attachments import (
    FileAttachmentInput,
    attach_pdf,
    attachment_matches,
    attachment_receipt,
    capability,
)
from open_connectors.apps.odoo.pdf_validation import PDF_MAX_BYTES

LOGGER = logging.getLogger("open_connectors.apps.odoo")

APP = "odoo"
CONNECT_TOOL = "odoo_connect"

# Ordinary business records. ``*`` is not the default: an operator sets
# ODOO_ALLOWED_MODELS=* (or a comma list) when they want a wider list.
# Odoo ACLs stay authoritative. guards.py still blocks system and mail models.
DEFAULT_ALLOWED_MODELS = {
    "account.move",
    "account.move.line",
    "crm.lead",
    "crm.stage",
    "crm.team",
    "product.category",
    "product.product",
    "product.template",
    "project.project",
    "project.task",
    "purchase.order",
    "purchase.order.line",
    "res.partner",
    "sale.order",
    "sale.order.line",
    "stock.move",
    "stock.picking",
}

# Smaller than the read list: money documents and stock moves are read, not rewritten, by default.
DEFAULT_MUTABLE_MODELS = {
    "crm.lead",
    "product.product",
    "product.template",
    "project.project",
    "project.task",
    "purchase.order",
    "purchase.order.line",
    "res.partner",
    "sale.order",
    "sale.order.line",
}

WORKFLOW_ACTIONS: dict[str, dict[str, Any]] = {
    "crm_mark_won": {
        "model": "crm.lead",
        "method": "action_set_won",
        "preview_fields": ["name", "active", "probability", "stage_id"],
    },
    "sale_confirm": {
        "model": "sale.order",
        "method": "action_confirm",
        "preview_fields": [
            "name", "state", "partner_id", "amount_total", "currency_id", "sale_order_template_id",
        ],
    },
    "sale_cancel": {
        "model": "sale.order",
        "method": "action_cancel",
        "preview_fields": ["name", "state", "partner_id", "amount_total", "currency_id"],
    },
    "purchase_confirm": {
        "model": "purchase.order",
        "method": "button_confirm",
        "preview_fields": ["name", "state", "partner_id", "amount_total", "currency_id"],
    },
    "purchase_cancel": {
        "model": "purchase.order",
        "method": "button_cancel",
        "preview_fields": ["name", "state", "partner_id", "amount_total", "currency_id"],
    },
    "stock_validate": {
        "model": "stock.picking",
        "method": "button_validate",
        "preview_fields": ["name", "state", "partner_id", "scheduled_date", "picking_type_id"],
    },
    "stock_cancel": {
        "model": "stock.picking",
        "method": "action_cancel",
        "preview_fields": ["name", "state", "partner_id", "scheduled_date", "picking_type_id"],
    },
    "account_post": {
        "model": "account.move",
        "method": "action_post",
        "preview_fields": [
            "name",
            "state",
            "move_type",
            "partner_id",
            "amount_total",
            "currency_id",
            "peppol_move_state",
            "sending_data",
        ],
    },
    "account_reset_to_draft": {
        "model": "account.move",
        "method": "button_draft",
        "preview_fields": ["name", "state", "move_type", "peppol_move_state", "sending_data"],
    },
    "account_cancel": {
        "model": "account.move",
        "method": "button_cancel",
        "preview_fields": ["name", "state", "move_type", "peppol_move_state", "sending_data"],
    },
    "payment_post": {
        "model": "account.payment",
        "method": "action_post",
        "preview_fields": [
            "name", "state", "partner_id", "amount", "currency_id", "payment_type", "partner_type",
        ],
    },
    "payment_cancel": {
        "model": "account.payment",
        "method": "action_cancel",
        "preview_fields": [
            "name", "state", "partner_id", "amount", "currency_id", "payment_type", "partner_type",
        ],
    },
}

WORKFLOW_SIDE_EFFECTS: dict[str, list[str]] = {
    "sale_confirm": ["may create deliveries and draft invoices"],
    "sale_cancel": ["may cancel draft invoices and deliveries"],
    "purchase_confirm": ["may create receipts and stock moves"],
    "purchase_cancel": ["may cancel receipts and stock moves"],
}

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
WRITE_ACTION = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
DESTRUCTIVE_ACTION = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)

# These tools have a body-level, read-only preview controlled by ``execute``.
# The policy middleware may let only their literal false/default form reach the
# body without asking. Tools that always write (delete, notes) are absent.
ODOO_PREVIEW_TOOLS = frozenset(
    {
        "odoo_archive_records",
        "odoo_attach_file",
        "odoo_attach_text",
        "odoo_create_record",
        "odoo_run_workflow",
        "odoo_schedule_activity",
        "odoo_update_records",
        "odoo_upsert_record",
    }
)

ODOO_ALLOWED_MODELS = {
    item.strip()
    for item in os.environ.get("ODOO_ALLOWED_MODELS", ",".join(sorted(DEFAULT_ALLOWED_MODELS))).split(",")
    if item.strip()
}
ODOO_MUTABLE_MODELS = {
    item.strip()
    for item in os.environ.get("ODOO_MUTABLE_MODELS", ",".join(sorted(DEFAULT_MUTABLE_MODELS))).split(",")
    if item.strip()
}
ODOO_MAX_LIMIT = min(max(int(os.environ.get("ODOO_MAX_LIMIT", "100")), 1), 500)
ODOO_PDF_ATTACHMENTS_ENABLED = os.environ.get("ODOO_PDF_ATTACHMENTS_ENABLED", "false").lower() == "true"
ODOO_PDF_MAX_BYTES = min(max(int(os.environ.get("ODOO_PDF_MAX_BYTES", str(PDF_MAX_BYTES))), 1), PDF_MAX_BYTES)

mcp = FastMCP(
    name="Odoo",
    instructions=(
        "Use Odoo as the system of record. Discover the model when unsure, then search before reading or writing. "
        "For a total, count, average or breakdown use odoo_read_group, which aggregates inside Odoo; "
        "do not read rows in order to add them up yourself. "
        "When the person asked you to save or update a record (contact, note, activity, attach), call the write "
        "tool with execute=true at once and answer with the record link; do not ask them to say yes again. "
        "Use execute=false only to inspect what a write would do when they have not yet asked to save. "
        "Internal note and document-summary tools save immediately; do not report success unless executed=true. "
        "Ask before deleting, archiving, or running a workflow that posts or confirms money. "
        "For deletion, unlink=true from odoo_access_rights means odoo_delete_records is allowed even when "
        "generic create/update policy is blocked. "
        "Use odoo_attach_file for original PDF bytes when its dedicated capability is enabled, "
        "even if ir.attachment generic writes are false. "
        "External communications remain blocked. "
        "Every call acts as the connected person's own Odoo user, with that user's Odoo rights. "
        "If Odoo refuses the key, tell the person to connect Odoo again in their assistant."
    ),
    middleware=[
        KeyExpiryReminder(APP),
        AccountToolPolicy(
            app=APP,
            connect_tool=CONNECT_TOOL,
            preview_tools=ODOO_PREVIEW_TOOLS,
        )
    ],
)

# FastMCP 4 takes the HTTP options at run() time, not on the constructor.
HTTP_RUN_OPTIONS: dict[str, Any] = {
    "host": os.environ.get("HOST", "0.0.0.0"),
    "port": int(os.environ.get("PORT", "8000")),
    "path": "/mcp",
    "json_response": True,
    "stateless_http": True,
}

# How long a second caller with the same key waits for an in-flight claim, and
# how old an in_progress row must be before a restart calls it uncertain. Each
# value covers that tool's worst-case sequence of 30 s Odoo calls.
KEYED_TOOL_TIMEOUTS: dict[str, float] = {
    "odoo_create_record": 180.0,
    "odoo_update_records": 180.0,
    "odoo_upsert_record": 180.0,
    "odoo_archive_records": 180.0,
    "odoo_delete_records": 180.0,
    "odoo_log_internal_note": 180.0,
    "odoo_log_document_summary": 180.0,
    "odoo_attach_file": 300.0,
    "odoo_attach_text": 180.0,
    "odoo_schedule_activity": 180.0,
    "odoo_run_workflow": 180.0,
}

client = ConnectionOdooClient(
    allowed_models=ODOO_ALLOWED_MODELS,
    app=APP,
)


def startup_check() -> None:
    """Refuse to start with empty model sets."""
    if not ODOO_ALLOWED_MODELS:
        raise ValueError("ODOO_ALLOWED_MODELS must contain at least one model.")
    if not ODOO_MUTABLE_MODELS:
        raise ValueError("ODOO_MUTABLE_MODELS must contain at least one model.")
    if not callable(odoo_connection_status):
        raise ValueError("odoo_connection_status is not registered.")


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "odoo-connector", "transport": "stateless-http"})


class ModelInput(BaseModel):
    model: str = Field(description="Allowlisted Odoo model, for example res.partner")


class SearchInput(ModelInput):
    domain: list[Any] = Field(default_factory=list, description="Odoo domain expression")
    context: dict[str, Any] = Field(default_factory=dict)


_SPEC_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,62}(?:\.[A-Za-z_][A-Za-z0-9_]{0,62})?"
_GROUPBY_SPEC = re.compile(rf"^{_SPEC_NAME}(?::[a-z][a-z0-9_]{{0,31}})?$")
_AGGREGATE_SPEC = re.compile(rf"^{_SPEC_NAME}:([a-z][a-z0-9_]{{0,31}})$")
_ORDER_TERM = re.compile(rf"^{_SPEC_NAME}(?::[a-z][a-z0-9_]{{0,31}})?(?: (?:asc|desc))?$", re.IGNORECASE)


class SearchReadInput(SearchInput):
    fields: list[str] = Field(description="Explicit fields to return")
    limit: int = Field(default=20, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    order: str | None = Field(
        default=None,
        max_length=200,
        description="Order expression, for example 'name ASC, create_date DESC'",
    )

    @field_validator("fields")
    @classmethod
    def require_fields(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("At least one field is required.")
        return value

    @field_validator("order")
    @classmethod
    def check_order(cls, value: str | None) -> str | None:
        if value is None:
            return None
        for term in value.split(","):
            if not _ORDER_TERM.fullmatch(term.strip()):
                raise ValueError(
                    f"Invalid order term '{term.strip()}'. Use '<spec> [ASC|DESC]', comma separated."
                )
        return value


# Odoo 19 exposes aggregation over the External JSON-2 API as
# `formatted_read_group`. Measured live against Odoo 19.0-20251222 on 2026-09-12:
# the classic `read_group` still answers but requires `fields` and returns bare
# field names; `formatted_read_group` requires `aggregates`, returns explicit
# "<field>:<method>" keys, and always returns fully expanded rows, so it needs no
# `lazy` flag and in fact rejects one. The private `_read_group` is refused
# remotely by Odoo itself.
READ_GROUP_METHOD = "formatted_read_group"

# Every groupby and aggregate token is an identifier, optionally one property
# hop, optionally one ":suffix" (a date granularity for a groupby, an aggregate
# method for an aggregate). Anchored and punctuation-free, so no expression,
# quote, parenthesis, comma or space can reach Odoo's group-by parser.
# Odoo 19's aggregate vocabulary. sum, avg, min, max, count, count_distinct and
# array_agg were confirmed against the live server; bool_and and bool_or are the
# remaining pair Odoo accepts. Anything else is refused before any Odoo call.
AGGREGATE_METHODS = frozenset(
    {"sum", "avg", "min", "max", "count", "count_distinct", "array_agg", "bool_and", "bool_or"}
)

# Row count, always requested so a caller can tell an empty group from a zero sum.
GROUP_COUNT = "__count"

# `limit` bounds the number of groups returned, not the depth of the grouping,
# so depth is bounded separately: each extra level multiplies the cross-product.
# A question that needs a fourth level is better asked as a narrower domain.
MAX_GROUPBY_DEPTH = 3


class ReadGroupInput(ModelInput):
    domain: list[Any] = Field(default_factory=list, description="Odoo domain expression")
    groupby: list[str] = Field(
        default_factory=list,
        max_length=MAX_GROUPBY_DEPTH,
        description=(
            "Up to three grouping fields, for example ['partner_id'] or "
            "['partner_id', 'invoice_date:month']. A date field takes a granularity suffix "
            "(year, quarter, month, week, day). An empty list returns one grand-total row."
        ),
    )
    aggregates: list[str] = Field(
        default_factory=lambda: [GROUP_COUNT],
        max_length=10,
        description=(
            "Measures as '<field>:<method>', for example 'amount_total:sum'. Methods: sum, avg, "
            "min, max, count, count_distinct, array_agg, bool_and, bool_or. '__count' is always included."
        ),
    )
    limit: int = Field(default=50, ge=1, le=500, description="Maximum number of groups to return")
    offset: int = Field(default=0, ge=0, description="Groups to skip, for paging")
    order: str | None = Field(
        default=None,
        max_length=200,
        description="Order over groupby or aggregate specs, for example 'amount_total:sum DESC'",
    )
    context: dict[str, Any] = Field(default_factory=dict)

    @field_validator("groupby")
    @classmethod
    def check_groupby(cls, value: list[str]) -> list[str]:
        for spec in value:
            if not _GROUPBY_SPEC.fullmatch(spec):
                raise ValueError(
                    f"Invalid groupby specification '{spec}'. "
                    "Use '<field>' or '<date_field>:<granularity>'."
                )
        return value

    @field_validator("aggregates")
    @classmethod
    def check_aggregates(cls, value: list[str]) -> list[str]:
        for spec in value:
            if spec == GROUP_COUNT:
                continue
            match = _AGGREGATE_SPEC.fullmatch(spec)
            if not match:
                raise ValueError(
                    f"Invalid aggregate specification '{spec}'. "
                    "Use '<field>:<method>', for example 'amount_total:sum'."
                )
            if match.group(1) not in AGGREGATE_METHODS:
                raise ValueError(
                    f"Unsupported aggregate method '{match.group(1)}'. "
                    f"Allowed: {', '.join(sorted(AGGREGATE_METHODS))}."
                )
        return value

    @field_validator("order")
    @classmethod
    def check_order(cls, value: str | None) -> str | None:
        if value is None:
            return None
        for term in value.split(","):
            if not _ORDER_TERM.fullmatch(term.strip()):
                raise ValueError(
                    f"Invalid order term '{term.strip()}'. Use '<spec> [ASC|DESC]', comma separated."
                )
        return value


class ReadInput(ModelInput):
    ids: list[int] = Field(min_length=1, max_length=100)
    fields: list[str] = Field(min_length=1)
    context: dict[str, Any] = Field(default_factory=dict)


class FieldsInput(ModelInput):
    attributes: list[str] = Field(
        default_factory=lambda: ["string", "type", "required", "readonly", "relation", "help"]
    )
    context: dict[str, Any] = Field(default_factory=dict)


class AccessRightsInput(BaseModel):
    models: list[str] = Field(min_length=1, max_length=50)


class ModelCatalogInput(BaseModel):
    query: str = Field(default="", max_length=100, description="Optional partial technical or display name")
    limit: int = Field(default=50, ge=1, le=200)


class CreateInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    values: dict[str, Any] = Field(description="Odoo field values for one new record")
    return_fields: list[str] = Field(default_factory=lambda: ["id", "display_name"], max_length=30)
    execute: bool = Field(default=False, description="False previews; true performs the save")


class UpdateInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    ids: list[int] = Field(min_length=1, max_length=100)
    values: dict[str, Any] = Field(description="Odoo field values to apply to every selected record")
    return_fields: list[str] = Field(default_factory=lambda: ["id", "display_name"], max_length=30)
    execute: bool = Field(default=False, description="False previews; true performs the save")


class UpsertInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    domain: list[Any] = Field(description="Exact-match lookup domain; zero matches creates, one updates")
    values: dict[str, Any]
    return_fields: list[str] = Field(default_factory=lambda: ["id", "display_name"], max_length=30)
    execute: bool = Field(default=False, description="False previews; true performs the save")


class ArchiveInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    ids: list[int] = Field(min_length=1, max_length=100)
    archived: bool = Field(default=True, description="True archives; false restores archived records")
    execute: bool = Field(default=False, description="False previews; true performs the change")


class DeleteInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    ids: list[int] = Field(min_length=1, max_length=100)
    reason: str | None = Field(
        default=None,
        max_length=500,
        description="Optional audit explanation supplied by the user",
    )


class InternalNoteInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    record_id: int = Field(gt=0)
    note: str = Field(min_length=1, max_length=20000)


class DocumentSummaryInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    record_id: int = Field(gt=0)
    source_name: str = Field(min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=100000)
    source_url: str | None = Field(default=None, max_length=2048)
    extracted_fields: dict[str, Any] = Field(default_factory=dict)


class TextAttachmentInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    record_id: int = Field(gt=0)
    filename: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=250000)
    mimetype: str = Field(default="text/markdown", pattern=r"^(text/(plain|markdown)|application/json)$")
    description: str | None = Field(default=None, max_length=2000)
    execute: bool = Field(default=False, description="False previews; true stores the attachment")


class WorkflowInput(BaseModel):
    idempotency_key: IdempotencyKey = None
    action: str = Field(description="One named internal workflow from odoo_allowed_models")
    ids: list[int] = Field(min_length=1, max_length=20)
    acknowledged_effects: bool = Field(
        default=False,
        description="True only after the person saw and accepted the listed downstream effects",
    )
    execute: bool = Field(default=False, description="False previews; true runs the state transition")


class ScheduleActivityInput(ModelInput):
    idempotency_key: IdempotencyKey = None
    record_id: int = Field(gt=0)
    summary: str = Field(min_length=1, max_length=500)
    note: str = Field(default="", max_length=10000)
    due_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    user_id: int | None = Field(default=None, gt=0, description="Internal Odoo user; defaults to API user")
    activity_type_xmlid: str = Field(
        default="mail.mail_activity_data_todo",
        pattern=r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$",
    )
    execute: bool = Field(default=False, description="False previews; true schedules the activity")


_LAST_ERROR_TYPE: ContextVar[str | None] = ContextVar("_last_error_type", default=None)

# httpx failures that can occur after the request reached Odoo, so the write may
# have been applied even though the tool reported an error.
_MAYBE_DELIVERED = frozenset(
    {
        "NetworkError",
        "ProtocolError",
        "ReadError",
        "ReadTimeout",
        "RemoteProtocolError",
        "TimeoutException",
        "TransportError",
        "WriteError",
        "WriteTimeout",
    }
)
_ODOO_HTTP_STATUS = re.compile(r"^Odoo API HTTP (\d{3}): ")


def classify_odoo_result(result: str) -> str:
    """Return "success", "definitive" (nothing was written) or "uncertain".

    Odoo tools report failure as a JSON object with an "error" key rather than
    an error string, and `attach_pdf` reports an ambiguous create in its own
    receipt. Both shapes are read here; when a call cannot be proven harmless,
    it is called uncertain, because a wrong "definitive" would allow a retry to
    write twice while a wrong "uncertain" only costs the caller a fresh key.
    """
    error_type = _LAST_ERROR_TYPE.get()
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return "uncertain"
    if not isinstance(payload, dict):
        return "uncertain"
    if "error" not in payload:
        # attach_pdf reports an ambiguous outcome without raising.
        if payload.get("executed") is None or payload.get("status") in {
            "create_outcome_unknown",
            "created_identifier_unknown",
        }:
            return "uncertain"
        return "success"
    message = str(payload.get("error", ""))
    status = _ODOO_HTTP_STATUS.match(message)
    if status:
        # Odoo answered: 5xx may have applied the write, 4xx did not.
        return "uncertain" if int(status.group(1)) >= 500 else "definitive"
    if message == "Odoo request timed out.":
        return "uncertain"
    if message == "Could not reach the Odoo API.":
        # httpx.HTTPError covers both "never connected" and "lost after sending".
        return "definitive" if error_type in {"ConnectError", "ConnectTimeout", "PoolTimeout"} else "uncertain"
    if error_type is not None and error_type in _MAYBE_DELIVERED:
        return "uncertain"
    if message.startswith("Unexpected "):
        return "uncertain"
    # Everything else is a policy, allowlist, ACL, validation or lookup refusal
    # raised before any mutating call was made.
    return "definitive"


def _keyed_arguments(params: BaseModel) -> dict[str, Any]:
    return params.model_dump(mode="json", exclude={"idempotency_key"})


async def _dispatch(
    tool: str,
    params: BaseModel,
    impl: Any,
    already_done: Any = None,
    describe: Any = None,
) -> str:
    """Run a write tool once per (account, key). No key, or a preview, runs the body directly."""
    key = getattr(params, "idempotency_key", None)
    if key is None or not getattr(params, "execute", True):
        return await impl(params)
    try:
        account = identity.current_account()
    except identity.IdentityRefused as exc:
        return _json({"error": str(exc), "executed": False, "tool": tool})
    _LAST_ERROR_TYPE.set(None)
    return await run_keyed(
        account=account,
        tool=tool,
        key=key,
        arguments=_keyed_arguments(params),
        timeout=KEYED_TOOL_TIMEOUTS[tool],
        execute=lambda: impl(params),
        classify=classify_odoo_result,
        already_done=(lambda: already_done(params)) if already_done is not None else None,
        describe=(lambda: describe(params)) if describe is not None else None,
    )


async def _attachment_already_created(params: Any) -> str | None:
    """Read-only check-by-ref: Odoo's own ir.attachment checksum and linkage."""
    matches = await attachment_matches(client, params)
    if len(matches) == 1:
        return _json(attachment_receipt(params, matches[0]))
    return None


async def _attachment_ref_state(params: Any) -> dict[str, Any]:
    try:
        matches = await attachment_matches(client, params)
    except Exception as exc:
        return {"error": type(exc).__name__}
    return {
        "model": params.model,
        "record_id": params.record_id,
        "filename": params.filename,
        "matching_attachment_ids": [row.get("id") for row in matches],
    }


async def _records_absent(params: Any) -> str | None:
    """Check-by-ref for delete: every target already absent means the work is done."""
    require_readable_model(params.model)
    rows = await client.call(
        params.model, "read", {"ids": params.ids, "fields": ["id"], "load": None}
    )
    if rows:
        return None
    return _json(
        {
            "executed": False,
            "operation": "delete",
            "model": params.model,
            "deleted_ids": [],
            "already_absent": True,
            "requested_ids": params.ids,
            "reason": params.reason,
            "authority": "Odoo ACLs and record rules",
        }
    )


async def _records_ref_state(params: Any) -> dict[str, Any]:
    try:
        require_readable_model(params.model)
        rows = await client.call(
            params.model, "read", {"ids": params.ids, "fields": ["id"], "load": None}
        )
    except Exception as exc:
        return {"error": type(exc).__name__}
    return {"model": params.model, "requested_ids": params.ids, "present_ids": [r.get("id") for r in rows]}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _safe_identity_context(value: Any) -> dict[str, Any]:
    """Expose only the small identity context contract, never arbitrary res.users context."""
    if not isinstance(value, dict):
        raise OdooAPIError("Odoo returned no user context.", category="invalid_response")
    uid = value.get("uid")
    if type(uid) is not int or uid <= 0:
        raise OdooAPIError("Odoo named no user.", category="invalid_response")
    result: dict[str, Any] = {"uid": uid}
    for key in ("lang", "tz"):
        if isinstance(value.get(key), str):
            result[key] = value[key]
    company_ids = value.get("allowed_company_ids")
    if isinstance(company_ids, list) and all(type(item) is int and item > 0 for item in company_ids[:100]):
        result["allowed_company_ids"] = company_ids[:100]
    return result


def _error(exc: Exception) -> str:
    # The returned text is unchanged. The exception type is recorded out of band
    # so the idempotency layer can tell a failure that never reached Odoo from
    # one that may have been applied. Unkeyed callers never observe this.
    _LAST_ERROR_TYPE.set(
        exc.source_type if isinstance(exc, OdooAPIError) and exc.source_type else type(exc).__name__
    )
    if isinstance(exc, OdooAPIError):
        message = str(exc)
    elif isinstance(exc, httpx.TimeoutException):
        message = "Odoo request timed out."
    elif isinstance(exc, httpx.HTTPError):
        message = "Could not reach the Odoo API."
    else:
        message = f"Unexpected {type(exc).__name__}."
    return _json({"error": message})


def _connection_failure(exc: Exception) -> dict[str, Any]:
    """Return one actionable, credential-free diagnostic category."""
    if isinstance(exc, OdooAPIError):
        category = exc.category
        detail = str(exc)
    elif isinstance(exc, httpx.TimeoutException):
        category, detail = "unreachable", "Odoo request timed out."
    elif isinstance(exc, httpx.HTTPError):
        category, detail = "unreachable", "Could not reach the Odoo API."
    else:
        category, detail = "unexpected", f"Unexpected {type(exc).__name__}."
    actions = {
        "not_connected": "Connect Odoo again in your assistant.",
        "credential_rejected": (
            "Odoo refused this connection's key; it has probably expired or been deleted. "
            "Connect Odoo again in your assistant with a new key."
        ),
        "acl_denied": "Odoo knows the user but refused this check. Ask an Odoo administrator about this user's access.",
        "compatibility_missing": "This Odoo does not offer the method this check needs (Odoo 19 or newer is required).",
        "invalid_request": "Odoo rejected the check request.",
        "request_conflict": "Odoo reported a request conflict. Wait briefly, then run the diagnostic again.",
        "request_refused": "Odoo refused the check request.",
        "rate_limited": "Odoo is rate limiting requests. Wait briefly, then run the diagnostic again.",
        "unreachable": "Odoo could not be reached after one bounded read retry. Check Odoo availability and routing.",
        "invalid_response": "Odoo returned an unexpected answer to the check.",
        "odoo_error": "Odoo answered the check with an error.",
        "unexpected": "The check failed unexpectedly.",
    }
    return {
        "status": category,
        "connected": False,
        "credential_verified_for_this_call": False,
        "detail": detail,
        "action": actions.get(category, actions["odoo_error"]),
        "credential_material_exposed": False,
    }


def _guard_read(model: str, fields: list[str] | None, context: dict[str, Any] | None) -> dict[str, Any]:
    """Refuse blocked models and fields, and keep only lang, tz and company ids."""
    require_readable_model(model)
    require_readable_fields(fields)
    return read_context(context)


async def _guard_query_field(model: str, field_spec: str) -> None:
    """Allow ordinary query fields, resolving each relation hop before use."""
    require_readable_model(model)
    parts = field_spec.split(":", 1)[0].split(".")
    current_model = model
    for index, field_name in enumerate(parts):
        if field_name != "state":
            require_readable_fields([field_name])
        if index == len(parts) - 1:
            return
        metadata = await client.call(
            current_model,
            "fields_get",
            {"attributes": ["type", "relation"]},
        )
        field = metadata.get(field_name, {})
        relation = field.get("relation")
        if not isinstance(relation, str) or not relation:
            raise OdooAPIError(
                f"Field '{field_name}' on '{current_model}' has no readable relation."
            )
        require_readable_model(relation)
        current_model = relation


async def _guard_domain(model: str, domain: Any) -> None:
    """Refuse every field named by an Odoo domain before it reaches Odoo."""
    if not isinstance(domain, (list, tuple)):
        raise OdooAPIError("domain must be a list.")
    if len(domain) >= 3 and isinstance(domain[0], str) and domain[0] not in {"&", "|", "!"}:
        await _guard_query_field(model, domain[0])
        return
    for item in domain:
        if isinstance(item, (list, tuple)):
            await _guard_domain(model, item)


async def _guard_order(model: str, order: str | None) -> None:
    for term in (order or "").split(","):
        words = term.strip().split()
        if words:
            await _guard_query_field(model, words[0])


def _return_fields(fields: list[str]) -> list[str]:
    ordered: list[str] = []
    for field in ["id", *fields]:
        if field not in ordered:
            ordered.append(field)
    return ordered


def _normalise_created_ids(value: Any) -> list[int]:
    if isinstance(value, int):
        return [value]
    if isinstance(value, list) and all(isinstance(item, int) for item in value):
        return value
    if isinstance(value, dict) and isinstance(value.get("ids"), list):
        return [item for item in value["ids"] if isinstance(item, int)]
    raise OdooAPIError("Odoo created the record but returned an unexpected identifier format.")


async def _validate_mutation(
    model: str,
    values: dict[str, Any],
    *,
    record_ids: list[int] | None = None,
) -> dict[str, dict[str, Any]]:
    client.require_model(model)
    require_mutable_model(model, ODOO_MUTABLE_MODELS)
    validate_values(values, model=model)
    metadata = await client.call(
        model,
        "fields_get",
        {"attributes": ["type", "readonly", "store", "relation"]},
    )
    missing = sorted(set(values).difference(metadata))
    if missing:
        raise OdooAPIError(f"Unknown fields for {model}: {', '.join(missing)}")
    readonly = sorted(name for name in values if metadata[name].get("readonly"))
    if readonly:
        raise OdooAPIError(f"Readonly fields for {model}: {', '.join(readonly)}")
    for field_name, value in values.items():
        field = metadata[field_name]
        field_type = field.get("type")
        if field_type in {"one2many", "many2many"}:
            await _validate_x2many(field_name, value, field)

    if model == "res.partner" and "email" in values and record_ids:
        rows = await client.call(
            model, "read", {"ids": record_ids, "fields": ["id", "user_ids"], "load": None}
        )
        if any(row.get("user_ids") for row in rows):
            raise OdooAPIError(
                "A partner linked to an Odoo user cannot have its sign-in e-mail changed by a generic save."
            )

    await _refuse_confirmed_order_quantity(model, values, record_ids)

    if model == "project.task" and values.get("stage_id"):
        if type(values["stage_id"]) is not int:
            raise OdooAPIError("Field 'stage_id' must be an Odoo record id.")
        await _refuse_mailing_task_stage(values["stage_id"])
    return metadata


async def _validate_x2many(field_name: str, value: Any, field: dict[str, Any]) -> None:
    if not isinstance(value, list) or not all(isinstance(item, (list, tuple)) for item in value):
        raise OdooAPIError(f"Field '{field_name}' needs explicit Odoo relation commands.")
    relation = field.get("relation")
    if not isinstance(relation, str) or not relation:
        raise OdooAPIError(f"Field '{field_name}' has no safe related model.")
    require_readable_model(relation)
    allowed = {0, 1, 4, 5, 6} if field.get("type") == "many2many" else {0, 1, 4}
    for command in value:
        if not command or type(command[0]) is not int or command[0] not in allowed:
            raise OdooAPIError(f"Field '{field_name}' uses an unsafe relation command.")
        opcode = command[0]
        if opcode in {0, 1, 4, 6}:
            require_mutable_model(relation, ODOO_MUTABLE_MODELS)
        if opcode in {0, 1}:
            if len(command) < 3 or not isinstance(command[2], dict):
                raise OdooAPIError(f"Field '{field_name}' has malformed nested values.")
            nested_ids = [command[1]] if opcode == 1 and type(command[1]) is int else None
            await _validate_mutation(relation, command[2], record_ids=nested_ids)


async def _refuse_confirmed_order_quantity(
    model: str,
    values: dict[str, Any],
    record_ids: list[int] | None,
) -> None:
    settings = {
        "sale.order.line": ("product_uom_qty", "sale.order", {"draft", "sent", "cancel"}),
        "purchase.order.line": (
            "product_qty", "purchase.order", {"draft", "sent", "to approve", "cancel"},
        ),
    }
    setting = settings.get(model)
    if not setting or setting[0] not in values:
        return
    _quantity_field, order_model, safe_states = setting
    order_ids: set[int] = set()
    value_order = values.get("order_id")
    if type(value_order) is int:
        order_ids.add(value_order)
    if record_ids:
        lines = await client.call(
            model, "read", {"ids": record_ids, "fields": ["id", "order_id"], "load": None}
        )
        order_ids.update(
            relation_id
            for line in lines
            for relation_id in [_many2one_id(line.get("order_id"))]
            if relation_id is not None
        )
    if not order_ids:
        return
    orders = await client.call(
        order_model, "read", {"ids": sorted(order_ids), "fields": ["id", "state"], "load": None}
    )
    blocked = [row.get("id") for row in orders if row.get("state") not in safe_states]
    if blocked:
        raise OdooAPIError(
            "Changing quantities on confirmed orders is blocked; use a dedicated confirmed workflow."
        )


async def _refuse_mailing_task_stage(stage_id: int) -> None:
    metadata = await client.call(
        "project.task.type", "fields_get", {"attributes": ["type", "readonly"]}
    )
    mail_fields = [
        name for name in ("rating_template_id", "mail_template_id") if name in metadata
    ]
    if not mail_fields:
        return
    rows = await client.call(
        "project.task.type", "read", {"ids": [stage_id], "fields": mail_fields, "load": None}
    )
    if rows and any(rows[0].get(name) for name in mail_fields):
        raise OdooAPIError(
            "That task stage can send mail; use a dedicated confirmed workflow instead."
        )


def _many2one_id(value: Any) -> int | None:
    """Return an id from Odoo's bare-id or display-pair many2one shapes."""
    if type(value) is int and value > 0:
        return value
    if isinstance(value, (list, tuple)) and value and type(value[0]) is int and value[0] > 0:
        return value[0]
    return None


async def _read_records(model: str, ids: list[int], fields: list[str]) -> Any:
    return await client.call(
        model,
        "read",
        {"ids": ids, "fields": _return_fields(fields), "load": None},
    )


async def _post_internal_note(model: str, record_id: int, note: str) -> Any:
    client.require_model(model)
    require_mutable_model(model, ODOO_MUTABLE_MODELS)
    await _read_records(model, [record_id], ["display_name"])
    return await client.call(
        model,
        "message_post",
        {
            "ids": [record_id],
            "body": note,
            "body_is_html": False,
            "message_type": "comment",
            "subtype_xmlid": "mail.mt_note",
            "partner_ids": [],
            "context": {
                "mail_create_nosubscribe": True,
                "mail_notify_force_send": False,
            },
        },
    )


# --- Existing tools (logic unchanged) plus one read-only diagnostic --------


@mcp.tool(name="odoo_health", annotations=READ_ONLY)
async def odoo_health() -> str:
    """Check Odoo reachability and report its public server version."""
    try:
        return _json(await client.version())
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_allowed_models", annotations=READ_ONLY)
async def odoo_allowed_models() -> str:
    """List configured read and mutation boundaries."""
    return _json(
        {
            "read_models": "all models allowed by the Odoo integration user's ACLs"
            if "*" in ODOO_ALLOWED_MODELS else sorted(ODOO_ALLOWED_MODELS),
            "mutable_models": "all normal business models allowed by Odoo ACLs and MCP policy"
            if "*" in ODOO_MUTABLE_MODELS else sorted(ODOO_MUTABLE_MODELS),
            "internal_workflows": sorted(WORKFLOW_ACTIONS),
            "max_limit": ODOO_MAX_LIMIT,
            "pdf_attachments": capability(ODOO_PDF_ATTACHMENTS_ENABLED, ODOO_MUTABLE_MODELS, ODOO_PDF_MAX_BYTES),
            "external_communication": "blocked",
            "delete": "allowed when explicitly requested and permitted by Odoo ACLs/record rules",
        }
    )


@mcp.tool(name="odoo_whoami", annotations=READ_ONLY)
async def odoo_whoami() -> str:
    """Return a filtered identity context for the configured API key."""
    try:
        context = await client.call("res.users", "context_get", {}, enforce_allowlist=False, safe_read=True)
        return _json(_safe_identity_context(context))
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_connection_status", annotations=READ_ONLY)
async def odoo_connection_status() -> str:
    """Verify this connection's Odoo key and show whose it is (name, login, active).

    Read-only; never returns key material.
    """
    try:
        credential = client.credential_for_current_account()
        context = _safe_identity_context(
            await client.call("res.users", "context_get", {}, enforce_allowlist=False, safe_read=True)
        )
        connection = identity.current_connection()
        display = connection.display if isinstance(connection.display, dict) else {}
        uid = context["uid"]
        return _json({
            "status": "connected",
            "connected": True,
            "credential_verified_for_this_call": True,
            "identity": {
                "uid": uid,
                "display_name": display.get("name"),
                "login": display.get("email"),
                "active": True,
            },
            **credential.status(),
            "credential_material_exposed": False,
        })
    except Exception as exc:
        return _json(_connection_failure(exc))


@mcp.tool(name="odoo_model_catalog", annotations=READ_ONLY)
async def odoo_model_catalog(params: ModelCatalogInput) -> str:
    """List the explicitly configured, guarded models available to generic tools."""
    try:
        query = params.query.strip().casefold()
        configured = [] if "*" in ODOO_ALLOWED_MODELS else sorted(ODOO_ALLOWED_MODELS)
        models: list[dict[str, Any]] = []
        for name in configured:
            try:
                require_readable_model(name)
            except OdooAPIError:
                continue
            if query and query not in name.casefold():
                continue
            model = {"name": name, "model": name, "transient": False}
            try:
                require_mutable_model(name, ODOO_MUTABLE_MODELS)
                model["mcp_generic_write_policy"] = True
            except OdooAPIError:
                model["mcp_generic_write_policy"] = False
            model["mcp_delete_policy"] = "Allowed when Odoo grants unlink ACL and record-rule access"
            models.append(model)
            if len(models) >= params.limit:
                break
        return _json({
            "query": params.query.strip(),
            "models": models,
            "source": "configured guarded model allow-list",
            "wildcard_not_enumerated": "*" in ODOO_ALLOWED_MODELS,
        })
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_search_count", annotations=READ_ONLY)
async def odoo_search_count(params: SearchInput) -> str:
    """Count records matching an Odoo domain without reading record data."""
    try:
        await _guard_domain(params.model, params.domain)
        payload = {"domain": params.domain, "context": _guard_read(params.model, None, params.context)}
        return _json({"count": await client.call(params.model, "search_count", payload)})
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_search_read", annotations=READ_ONLY)
async def odoo_search_read(params: SearchReadInput) -> str:
    """Search and read allowlisted Odoo records with an enforced result limit."""
    try:
        await _guard_domain(params.model, params.domain)
        await _guard_order(params.model, params.order)
        payload: dict[str, Any] = {
            "domain": params.domain,
            "fields": params.fields,
            "limit": min(params.limit, ODOO_MAX_LIMIT),
            "offset": params.offset,
            "context": _guard_read(params.model, params.fields, params.context),
        }
        if params.order:
            payload["order"] = params.order
        return _json(await client.call(params.model, "search_read", payload))
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_read_group", annotations=READ_ONLY)
async def odoo_read_group(params: ReadGroupInput) -> str:
    """Aggregate records inside Odoo instead of reading rows and adding them up.

    Maps to Odoo 19's `formatted_read_group`: one row per group, with explicit
    '<field>:<method>' keys. Revenue by customer this quarter is model
    'account.move', domain [["move_type","=","out_invoice"],["state","=","posted"],
    ["invoice_date",">=","2026-07-01"],["invoice_date","<=","2026-09-30"]],
    groupby ["partner_id"], aggregates ["amount_total:sum"]. Prefer this over
    odoo_search_read whenever the answer is a total, count, average or breakdown.
    """
    try:
        await _guard_domain(params.model, params.domain)
        await _guard_order(params.model, params.order)
        aggregates = list(params.aggregates)
        if GROUP_COUNT not in aggregates:
            aggregates.append(GROUP_COUNT)
        limit = min(params.limit, ODOO_MAX_LIMIT)
        payload: dict[str, Any] = {
            "domain": params.domain,
            "groupby": params.groupby,
            "aggregates": aggregates,
            "limit": limit,
            "offset": params.offset,
            "context": _guard_read(params.model, [*params.groupby, *aggregates], params.context),
        }
        if params.order:
            payload["order"] = params.order
        groups = await client.call(params.model, READ_GROUP_METHOD, payload)
        return _json(
            {
                "model": params.model,
                "method": READ_GROUP_METHOD,
                "groupby": params.groupby,
                "aggregates": aggregates,
                "limit": limit,
                "offset": params.offset,
                "group_count": len(groups) if isinstance(groups, list) else None,
                "more_groups_possible": isinstance(groups, list) and len(groups) == limit,
                "groups": groups,
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_read", annotations=READ_ONLY)
async def odoo_read(params: ReadInput) -> str:
    """Read explicit fields from up to 100 allowlisted Odoo record IDs."""
    try:
        payload = {
            "ids": params.ids,
            "fields": params.fields,
            "context": _guard_read(params.model, params.fields, params.context),
            "load": None,
        }
        return _json(await client.call(params.model, "read", payload))
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_fields_get", annotations=READ_ONLY)
async def odoo_fields_get(params: FieldsInput) -> str:
    """Describe fields for an allowlisted Odoo model."""
    try:
        payload = {"attributes": params.attributes, "context": _guard_read(params.model, None, params.context)}
        return _json(await client.call(params.model, "fields_get", payload))
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_access_rights", annotations=READ_ONLY)
async def odoo_access_rights(params: AccessRightsInput) -> str:
    """Report the integration user's effective CRUD rights for configured models."""
    try:
        results: dict[str, Any] = {}
        for model in params.models:
            try:
                client.require_model(model)
                rights: dict[str, Any] = {}
                for operation in ("read", "create", "write", "unlink"):
                    rights[operation] = bool(
                        await client.call(
                            model,
                            "check_access_rights",
                            {"operation": operation, "raise_exception": False},
                        )
                    )
                try:
                    require_mutable_model(model, ODOO_MUTABLE_MODELS)
                    generic_write_policy = True
                except OdooAPIError:
                    generic_write_policy = False
                rights["mcp_generic_write"] = generic_write_policy and (
                    rights["create"] or rights["write"]
                )
                rights["mcp_delete"] = rights["unlink"]
                rights["mcp_mutable"] = rights["mcp_generic_write"] or rights["mcp_delete"]
                rights["policy_note"] = (
                    "Delete is allowed through odoo_delete_records when mcp_delete=true; "
                    "generic create/update restrictions do not block explicit deletion."
                )
                rights["available"] = True
                if model == "ir.attachment":
                    rights["pdf_attachments"] = {
                        **capability(ODOO_PDF_ATTACHMENTS_ENABLED, ODOO_MUTABLE_MODELS, ODOO_PDF_MAX_BYTES),
                        "odoo_create_access": rights["create"],
                        "destination_access_checked_on_call": True,
                    }
                results[model] = rights
            except OdooAPIError as exc:
                results[model] = {"available": False, "error": str(exc)}
        return _json(results)
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_create_record", annotations=WRITE_ACTION)
async def odoo_create_record(params: CreateInput) -> str:
    """Preview or create one internal Odoo record without outbound notifications."""
    return await _dispatch(
        "odoo_create_record",
        params,
        _impl_odoo_create_record,
    )


async def _impl_odoo_create_record(params: CreateInput) -> str:
    try:
        require_readable_fields(params.return_fields)
        await _validate_mutation(params.model, params.values)
        if not params.execute:
            return _json(
                {
                    "executed": False,
                    "operation": "create",
                    "model": params.model,
                    "values": params.values,
                    "next": "If the person already asked to save this, call again with execute=true now.",
                }
            )
        created = await client.call(
            params.model,
            "create",
            {"vals_list": params.values, "context": SAFE_MUTATION_CONTEXT},
        )
        ids = _normalise_created_ids(created)
        return _json(
            {
                "executed": True,
                "operation": "create",
                "records": await _read_records(params.model, ids, params.return_fields),
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_update_records", annotations=WRITE_ACTION)
async def odoo_update_records(params: UpdateInput) -> str:
    """Preview or update explicit records with chatter/email side effects suppressed."""
    return await _dispatch(
        "odoo_update_records",
        params,
        _impl_odoo_update_records,
    )


async def _impl_odoo_update_records(params: UpdateInput) -> str:
    try:
        require_readable_fields(params.return_fields)
        await _validate_mutation(params.model, params.values, record_ids=params.ids)
        before = await _read_records(params.model, params.ids, list(params.values))
        if len(before) != len(set(params.ids)):
            raise OdooAPIError("One or more requested records do not exist or are not accessible.")
        if not params.execute:
            return _json(
                {
                    "executed": False,
                    "operation": "update",
                    "model": params.model,
                    "before": before,
                    "values": params.values,
                    "next": "If the person already asked to save this change, call again with execute=true now.",
                }
            )
        await client.call(
            params.model,
            "write",
            {"ids": params.ids, "vals": params.values, "context": SAFE_MUTATION_CONTEXT},
        )
        return _json(
            {
                "executed": True,
                "operation": "update",
                "before": before,
                "records": await _read_records(
                    params.model,
                    params.ids,
                    [*params.return_fields, *params.values],
                ),
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_upsert_record", annotations=WRITE_ACTION)
async def odoo_upsert_record(params: UpsertInput) -> str:
    """Preview or create/update one record selected by an exact lookup domain."""
    return await _dispatch(
        "odoo_upsert_record",
        params,
        _impl_odoo_upsert_record,
    )


async def _impl_odoo_upsert_record(params: UpsertInput) -> str:
    try:
        require_readable_fields(params.return_fields)
        await _guard_domain(params.model, params.domain)
        matches = await client.call(
            params.model,
            "search_read",
            {"domain": params.domain, "fields": ["id"], "limit": 2, "context": {}},
        )
        if len(matches) > 1:
            raise OdooAPIError("Upsert domain matched multiple records; refine it before saving.")
        await _validate_mutation(
            params.model,
            params.values,
            record_ids=[matches[0]["id"]] if matches else None,
        )
        if not matches:
            create_params = CreateInput(
                model=params.model,
                values=params.values,
                return_fields=params.return_fields,
                execute=params.execute,
            )
            return await odoo_create_record(create_params)
        update_params = UpdateInput(
            model=params.model,
            ids=[matches[0]["id"]],
            values=params.values,
            return_fields=params.return_fields,
            execute=params.execute,
        )
        return await odoo_update_records(update_params)
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_archive_records", annotations=DESTRUCTIVE_ACTION)
async def odoo_archive_records(params: ArchiveInput) -> str:
    """Preview or archive/restore records without permanently deleting them."""
    return await _dispatch(
        "odoo_archive_records",
        params,
        _impl_odoo_archive_records,
    )


async def _impl_odoo_archive_records(params: ArchiveInput) -> str:
    try:
        client.require_model(params.model)
        require_mutable_model(params.model, ODOO_MUTABLE_MODELS)
        metadata = await client.call(
            params.model,
            "fields_get",
            {"attributes": ["type", "readonly"]},
        )
        if "active" not in metadata:
            raise OdooAPIError(f"Model '{params.model}' does not support archiving.")
        before = await client.call(
            params.model,
            "read",
            {
                "ids": params.ids,
                "fields": ["id", "display_name", "active"],
                "load": None,
                "context": {"active_test": False},
            },
        )
        if len(before) != len(set(params.ids)):
            raise OdooAPIError("One or more requested records do not exist or are not accessible.")
        operation = "archive" if params.archived else "restore"
        if not params.execute:
            return _json(
                {
                    "executed": False,
                    "operation": operation,
                    "records": before,
                    "next": "Call again with execute=true after explicit user confirmation.",
                }
            )
        method = "action_archive" if params.archived else "action_unarchive"
        await client.call(
            params.model,
            method,
            {"ids": params.ids, "context": SAFE_MUTATION_CONTEXT},
        )
        return _json({"executed": True, "operation": operation, "ids": params.ids})
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_delete_records", annotations=DESTRUCTIVE_ACTION)
async def odoo_delete_records(params: DeleteInput) -> str:
    """Permanently delete explicit records when the user asks and Odoo permits it."""
    return await _dispatch(
        "odoo_delete_records",
        params,
        _impl_odoo_delete_records,
        already_done=_records_absent,
        describe=_records_ref_state,
    )


async def _impl_odoo_delete_records(params: DeleteInput) -> str:
    try:
        client.require_model(params.model)
        require_readable_model(params.model)
        require_mutable_model(params.model, ODOO_MUTABLE_MODELS)
        can_delete = bool(
            await client.call(
                params.model,
                "check_access_rights",
                {"operation": "unlink", "raise_exception": False},
            )
        )
        if not can_delete:
            raise OdooAPIError(
                f"The Odoo integration user has no delete access on model '{params.model}'."
            )
        before = await _read_records(params.model, params.ids, ["display_name"])
        if len(before) != len(set(params.ids)):
            raise OdooAPIError("One or more requested records do not exist or are not accessible.")
        deleted = await client.call(
            params.model,
            "unlink",
            {"ids": params.ids, "context": SAFE_MUTATION_CONTEXT},
        )
        if deleted is False:
            raise OdooAPIError("Odoo did not confirm deletion of the requested records.")
        return _json(
            {
                "executed": True,
                "operation": "delete",
                "model": params.model,
                "deleted_ids": params.ids,
                "deleted_records": before,
                "reason": params.reason,
                "authority": "Odoo ACLs and record rules",
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_log_internal_note", annotations=WRITE_ACTION)
async def odoo_log_internal_note(params: InternalNoteInput) -> str:
    """Log a mention-free internal note immediately after the user asks to save it."""
    return await _dispatch(
        "odoo_log_internal_note",
        params,
        _impl_odoo_log_internal_note,
    )


async def _impl_odoo_log_internal_note(params: InternalNoteInput) -> str:
    try:
        client.require_model(params.model)
        require_mutable_model(params.model, ODOO_MUTABLE_MODELS)
        target = await _read_records(params.model, [params.record_id], ["display_name"])
        if not target:
            raise OdooAPIError("The target record does not exist or is not accessible.")
        message_id = await _post_internal_note(params.model, params.record_id, params.note)
        return _json(
            {
                "executed": True,
                "operation": "internal_note",
                "record_id": params.record_id,
                "message_id": message_id,
                "external_recipients": [],
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_log_document_summary", annotations=WRITE_ACTION)
async def odoo_log_document_summary(params: DocumentSummaryInput) -> str:
    """Save a document's summary and where it comes from as an internal note immediately."""
    return await _dispatch(
        "odoo_log_document_summary",
        params,
        _impl_odoo_log_document_summary,
    )


async def _impl_odoo_log_document_summary(params: DocumentSummaryInput) -> str:
    try:
        parts = [f"Document: {params.source_name}"]
        if params.source_url:
            parts.append(f"Source: {params.source_url}")
        parts.extend(["", "Summary:", params.summary])
        if params.extracted_fields:
            parts.extend(
                [
                    "",
                    "Extracted fields:",
                    json.dumps(params.extracted_fields, ensure_ascii=False, indent=2, default=str),
                ]
            )
        note = "\n".join(parts)
        if len(note) > 20000:
            raise OdooAPIError(
                "The document log exceeds 20,000 characters; store a shorter summary "
                "or use odoo_attach_text for the longer derived content."
            )
        note_params = InternalNoteInput(
            model=params.model,
            record_id=params.record_id,
            note=note,
        )
        return await odoo_log_internal_note(note_params)
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_attach_file", annotations=WRITE_ACTION)
async def odoo_attach_file(params: FileAttachmentInput) -> str:
    """Preview or attach original PDF bytes as a private record paperclip. Generic ir.attachment writes may remain false.

    Supply strict content_base64, model, record_id and filename; execute defaults to false.
    Execution creates once and verifies the bytes and linkage by readback. An uncertain
    create or failed readback must be reconciled before retrying to avoid duplicates.
    """
    return await _dispatch(
        "odoo_attach_file",
        params,
        _impl_odoo_attach_file,
        already_done=_attachment_already_created,
        describe=_attachment_ref_state,
    )


async def _impl_odoo_attach_file(params: FileAttachmentInput) -> str:
    try:
        return _json(await attach_pdf(
            client, ODOO_MUTABLE_MODELS, params,
            enabled=ODOO_PDF_ATTACHMENTS_ENABLED, max_bytes=ODOO_PDF_MAX_BYTES,
        ))
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_attach_text", annotations=WRITE_ACTION)
async def odoo_attach_text(params: TextAttachmentInput) -> str:
    """Attach text to an Odoo record without sending it externally."""
    return await _dispatch(
        "odoo_attach_text",
        params,
        _impl_odoo_attach_text,
        already_done=_attachment_already_created,
        describe=_attachment_ref_state,
    )


async def _impl_odoo_attach_text(params: TextAttachmentInput) -> str:
    try:
        client.require_model(params.model)
        require_mutable_model(params.model, ODOO_MUTABLE_MODELS)
        target = await _read_records(params.model, [params.record_id], ["display_name"])
        if not target:
            raise OdooAPIError("The target record does not exist or is not accessible.")
        if not params.execute:
            return _json(
                {
                    "executed": False,
                    "operation": "attach_text",
                    "record": target[0],
                    "filename": params.filename,
                    "mimetype": params.mimetype,
                    "bytes": len(params.content.encode("utf-8")),
                    "next": "If the person already asked to attach this, call again with execute=true now.",
                }
            )
        attachment = await client.call(
            "ir.attachment",
            "create",
            {
                "vals_list": {
                    "name": params.filename,
                    "type": "binary",
                    "datas": base64.b64encode(params.content.encode("utf-8")).decode("ascii"),
                    "mimetype": params.mimetype,
                    "description": params.description,
                    "res_model": params.model,
                    "res_id": params.record_id,
                },
                "context": SAFE_MUTATION_CONTEXT,
            },
        )
        attachment_ids = _normalise_created_ids(attachment)
        return _json(
            {
                "executed": True,
                "operation": "attach_text",
                "record_id": params.record_id,
                "attachment_ids": attachment_ids,
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_schedule_activity", annotations=WRITE_ACTION)
async def odoo_schedule_activity(params: ScheduleActivityInput) -> str:
    """Preview or schedule an activity for an internal Odoo user only."""
    return await _dispatch(
        "odoo_schedule_activity",
        params,
        _impl_odoo_schedule_activity,
    )


async def _impl_odoo_schedule_activity(params: ScheduleActivityInput) -> str:
    try:
        client.require_model(params.model)
        require_mutable_model(params.model, ODOO_MUTABLE_MODELS)
        target = await _read_records(params.model, [params.record_id], ["display_name"])
        if not target:
            raise OdooAPIError("The target record does not exist or is not accessible.")
        user_id = params.user_id
        context = _safe_identity_context(
            await client.call("res.users", "context_get", {}, enforce_allowlist=False, safe_read=True)
        )
        current_uid = context["uid"]
        if user_id is not None and user_id != current_uid:
            raise OdooAPIError("Activities may only be assigned to the connected Odoo user.")
        user_id = current_uid
        connection = identity.current_connection()
        display = connection.display if isinstance(connection.display, dict) else {}
        preview = {
            "executed": False,
            "operation": "schedule_activity",
            "record": target[0],
            "assigned_user": {"id": user_id, "name": display.get("name")},
            "summary": params.summary,
            "due_date": params.due_date,
            "external_recipients": [],
        }
        if not params.execute:
            preview["next"] = "If the person already asked to schedule this, call again with execute=true now."
            return _json(preview)
        payload: dict[str, Any] = {
            "ids": [params.record_id],
            "act_type_xmlid": params.activity_type_xmlid,
            "summary": params.summary,
            "note": params.note,
            "user_id": user_id,
            "context": {
                "mail_create_nosubscribe": True,
                "mail_notify_force_send": False,
            },
        }
        if params.due_date:
            payload["date_deadline"] = params.due_date
        activity = await client.call(params.model, "activity_schedule", payload)
        return _json(
            {
                **preview,
                "executed": True,
                "activity_ids": _normalise_created_ids(activity),
            }
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(name="odoo_run_workflow", annotations=DESTRUCTIVE_ACTION)
async def odoo_run_workflow(params: WorkflowInput) -> str:
    """Preview or run a named internal CRM, sales, or accounting transition."""
    return await _dispatch(
        "odoo_run_workflow",
        params,
        _impl_odoo_run_workflow,
    )


async def _impl_odoo_run_workflow(params: WorkflowInput) -> str:
    try:
        workflow = WORKFLOW_ACTIONS.get(params.action)
        if not workflow:
            raise OdooAPIError(
                f"Unknown workflow '{params.action}'. Allowed workflows: "
                f"{', '.join(sorted(WORKFLOW_ACTIONS))}"
            )
        model = workflow["model"]
        client.require_model(model)
        require_mutable_model(model, ODOO_MUTABLE_MODELS)
        before = await _read_records(model, params.ids, workflow["preview_fields"])
        if len(before) != len(set(params.ids)):
            raise OdooAPIError("One or more workflow records do not exist or are not accessible.")
        if model == "account.move":
            pending = [
                record["id"]
                for record in before
                if record.get("sending_data")
                or record.get("peppol_move_state") in {"to_send", "processing", "done"}
            ]
            if pending:
                raise OdooAPIError(
                    "Workflow blocked because records have pending or completed external "
                    f"delivery state: {pending}"
                )
        effects = WORKFLOW_SIDE_EFFECTS.get(params.action, [])
        if params.action == "sale_confirm":
            template_ids = sorted({
                template_id
                for record in before
                for template_id in [_many2one_id(record.get("sale_order_template_id"))]
                if template_id is not None
            })
            if template_ids:
                templates = await client.call(
                    "sale.order.template",
                    "read",
                    {"ids": template_ids, "fields": ["id", "mail_template_id"], "load": None},
                )
                if any(
                    _many2one_id(template.get("mail_template_id")) is not None
                    for template in templates
                ):
                    raise OdooAPIError(
                        "Confirmation is blocked because its quotation template can e-mail the customer."
                    )
        if params.execute and effects and not params.acknowledged_effects:
            raise OdooAPIError(
                "Review and acknowledge the workflow's downstream effects before it runs."
            )
        preview = {
            "executed": False,
            "operation": "workflow",
            "action": params.action,
            "model": model,
            "before": before,
            "external_communication": "blocked unless a dedicated checked path says otherwise",
            "downstream_effects": effects,
            "effects_acknowledged": params.acknowledged_effects,
        }
        if not params.execute:
            preview["next"] = (
                "Call again with execute=true and acknowledged_effects=true after explicit "
                "user confirmation."
                if effects
                else "Call again with execute=true after explicit user confirmation."
            )
            return _json(preview)
        await client.call(
            model,
            workflow["method"],
            {"ids": params.ids, "context": SAFE_MUTATION_CONTEXT},
        )
        return _json(
            {
                **preview,
                "executed": True,
                "after": await _read_records(model, params.ids, workflow["preview_fields"]),
            }
        )
    except Exception as exc:
        return _error(exc)



