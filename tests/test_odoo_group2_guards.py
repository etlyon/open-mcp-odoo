"""Regression tests for the group-2 Odoo read and write guard findings.

No network, credential, hosted connector, or real account is used.
"""

from __future__ import annotations

import json
import unittest

from open_connectors.apps.odoo import tools
from open_connectors.apps.odoo.client import OdooAPIError
from open_connectors.apps.odoo.guards import (
    SAFE_MUTATION_CONTEXT,
    require_readable_fields,
    require_readable_model,
    validate_values,
)


class FakeOdoo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.metadata: dict[str, dict] = {}
        self.reads: dict[tuple[str, tuple[int, ...]], list[dict]] = {}

    def require_model(self, _model: str) -> None:
        return None

    async def call(self, model: str, method: str, payload: dict, **_options):
        self.calls.append((model, method, payload))
        if method == "fields_get":
            return self.metadata.get(model, {})
        if method == "read":
            key = (model, tuple(payload.get("ids", [])))
            if key in self.reads:
                return self.reads[key]
            return [{"id": item, "display_name": f"Record {item}"} for item in payload.get("ids", [])]
        if method == "check_access_rights":
            return True
        if method in {"write", "unlink", "action_confirm"}:
            return True
        if method == "create":
            return 91
        if method == "search_read":
            return []
        raise AssertionError(f"unexpected call: {model}.{method} {payload}")


class OdooGroup2Guards(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.saved_client = tools.client
        self.fake = FakeOdoo()
        tools.client = self.fake

    def tearDown(self) -> None:
        tools.client = self.saved_client

    def test_o5_credentials_and_company_are_not_default_reads(self):
        self.assertNotIn("res.company", tools.DEFAULT_ALLOWED_MODELS)
        for field in ("l10n_ro_edi_client_secret", "access_token", "my_api_key", "smtp_password"):
            with self.subTest(field=field), self.assertRaises(OdooAPIError):
                require_readable_fields([field])

    def test_o13_dotted_read_specs_are_refused(self):
        for field in ("order_id.access_token", "user_id.login", "message_ids.body"):
            with self.subTest(field=field), self.assertRaises(OdooAPIError):
                require_readable_fields([field])

    def test_o25_wildcard_never_opens_system_model_families(self):
        for model in (
            "fetchmail.server", "res.users.deletion", "res.groups.implied", "res.config.settings",
            "auth_totp.device", "change.password.user",
        ):
            with self.subTest(model=model), self.assertRaises(OdooAPIError):
                require_readable_model(model)

    def test_o6_o20_o21_o23_o24_sensitive_generic_fields_are_blocked(self):
        cases = {
            "project.project": ["privacy_visibility", "alias_contact", "alias_bounced_content"],
            "purchase.order": ["receipt_reminder_email", "reminder_date_before_receipt"],
            "res.partner": ["autopost_bills"],
            "product.template": ["email_template_id", "is_published", "website_id", "publish_date"],
            "crm.lead": ["stage_id", "probability"],
            "project.task": ["email_cc", "parent_id", "project_id"],
        }
        for model, fields in cases.items():
            for field in fields:
                with self.subTest(model=model, field=field), self.assertRaises(OdooAPIError):
                    validate_values({field: 1}, model=model)

    def test_o7_relation_opcode_must_be_a_plain_integer(self):
        for opcode in (1.0, 2.0, True, "1"):
            with self.subTest(opcode=opcode), self.assertRaises(OdooAPIError):
                validate_values({"line_ids": [[opcode, 7, {"name": "x"}]]}, model="sale.order")

    async def test_o3_nested_relation_cannot_reach_a_closed_model(self):
        self.fake.metadata["res.partner"] = {
            "user_ids": {"type": "one2many", "relation": "res.users", "readonly": False},
        }
        with self.assertRaises(OdooAPIError):
            await tools._validate_mutation(
                "res.partner", {"user_ids": [[1, 2, {"name": "Changed"}]]}
            )

    async def test_o3_relation_link_cannot_reach_a_non_changeable_model(self):
        self.fake.metadata["res.partner"] = {
            "company_ids": {"type": "many2many", "relation": "res.company", "readonly": False},
        }
        with self.assertRaises(OdooAPIError):
            await tools._validate_mutation("res.partner", {"company_ids": [[4, 2, 0]]})

    async def test_o8_o9_x2many_accepts_only_safe_explicit_commands(self):
        self.fake.metadata["sale.order"] = {
            "order_line": {"type": "one2many", "relation": "sale.order.line", "readonly": False},
        }
        for value in (None, False, [55], [[5, 0, 0]], [[6, 0, []]]):
            with self.subTest(value=value), self.assertRaises(OdooAPIError):
                await tools._validate_mutation("sale.order", {"order_line": value})

    async def test_o10_properties_cannot_change_or_delete_definitions(self):
        self.fake.metadata["crm.lead"] = {
            "lead_properties": {"type": "properties", "readonly": False},
        }
        for marker in ("definition_deleted", "definition_changed", "definition_id"):
            with self.subTest(marker=marker), self.assertRaises(OdooAPIError):
                await tools._validate_mutation(
                    "crm.lead", {"lead_properties": [{"name": "x", marker: True}]}
                )

    async def test_o4_user_linked_partner_email_is_not_a_generic_save(self):
        self.fake.metadata["res.partner"] = {
            "email": {"type": "char", "readonly": False},
        }
        self.fake.reads[("res.partner", (7,))] = [{"id": 7, "user_ids": [42]}]
        with self.assertRaises(OdooAPIError):
            await tools._validate_mutation(
                "res.partner", {"email": "new@example.test"}, record_ids=[7]
            )

    async def test_o14_blocked_return_fields_stop_a_write_before_it_runs(self):
        self.fake.metadata["res.partner"] = {
            "name": {"type": "char", "readonly": False},
        }
        result = json.loads(await tools._impl_odoo_update_records(tools.UpdateInput(
            model="res.partner", ids=[7], values={"name": "Safe"},
            return_fields=["access_token"], execute=True,
        )))
        self.assertIn("error", result)
        self.assertFalse(any(method == "write" for _model, method, _payload in self.fake.calls))

    async def test_o15_delete_needs_the_generic_mutation_boundary(self):
        result = json.loads(await tools._impl_odoo_delete_records(tools.DeleteInput(
            model="account.move", ids=[3], reason="test",
        )))
        self.assertIn("error", result)
        self.assertFalse(any(method == "unlink" for _model, method, _payload in self.fake.calls))

    async def test_o17_domains_and_orders_cannot_question_closed_fields(self):
        count = json.loads(await tools.odoo_search_count(tools.SearchInput(
            model="res.partner", domain=[["user_ids.login", "=like", "a%"]],
        )))
        ordered = json.loads(await tools.odoo_search_read(tools.SearchReadInput(
            model="sale.order", domain=[], fields=["name"], order="access_token DESC",
        )))
        self.assertIn("error", count)
        self.assertIn("error", ordered)
        self.assertFalse(self.fake.calls)

    async def test_o13_groupby_cannot_hop_to_a_closed_field(self):
        result = json.loads(await tools.odoo_read_group(tools.ReadGroupInput(
            model="sale.order.line", groupby=["order_id.access_token"],
        )))
        self.assertIn("error", result)
        self.assertFalse(self.fake.calls)

    async def test_o16_confirmed_order_quantities_need_a_dedicated_guard(self):
        for model, field, order_model in (
            ("sale.order.line", "product_uom_qty", "sale.order"),
            ("purchase.order.line", "product_qty", "purchase.order"),
        ):
            self.fake.metadata[model] = {field: {"type": "float", "readonly": False}}
            self.fake.reads[(model, (5,))] = [{"id": 5, "order_id": [9, "Order"]}]
            self.fake.reads[(order_model, (9,))] = [{"id": 9, "state": "done"}]
            with self.subTest(model=model), self.assertRaises(OdooAPIError):
                await tools._validate_mutation(model, {field: 50}, record_ids=[5])

    async def test_o18_mail_sending_task_stage_is_refused(self):
        self.fake.metadata["project.task"] = {
            "stage_id": {"type": "many2one", "relation": "project.task.type", "readonly": False},
        }
        self.fake.metadata["project.task.type"] = {
            "rating_template_id": {"type": "many2one", "readonly": False},
            "mail_template_id": {"type": "many2one", "readonly": False},
        }
        self.fake.reads[("project.task.type", (8,))] = [
            {"id": 8, "rating_template_id": [9, "Rating"]},
        ]
        with self.assertRaises(OdooAPIError):
            await tools._validate_mutation("project.task", {"stage_id": 8})

    async def test_o19_sale_template_mail_is_not_silently_sent(self):
        self.fake.reads[("sale.order", (4,))] = [{
            "id": 4, "display_name": "S0004", "sale_order_template_id": [6, "Template"],
        }]
        self.fake.reads[("sale.order.template", (6,))] = [{
            "id": 6, "mail_template_id": [7, "Confirmation"],
        }]
        result = json.loads(await tools._impl_odoo_run_workflow(tools.WorkflowInput(
            action="sale_confirm", ids=[4], execute=True, acknowledged_effects=True,
        )))
        self.assertIn("error", result)
        self.assertFalse(any(method == "action_confirm" for _model, method, _payload in self.fake.calls))

    def test_o22_safe_context_suppresses_auto_subscribe_notifications(self):
        self.assertIs(SAFE_MUTATION_CONTEXT.get("mail_auto_subscribe_no_notify"), True)


if __name__ == "__main__":
    unittest.main()
