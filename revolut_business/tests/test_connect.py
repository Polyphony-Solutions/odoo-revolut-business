import hmac
import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged
from .. import vault
from ..models import connect
from ..vault import callback_token, configuration, parameter
from ..webhook import CallbackBudget, verified_signal


class TestSetup(TransactionCase):
    def test_project_profile_and_host_override(self):
        params = self.env["ir.config_parameter"].sudo()
        company = self.env.company.id
        with TemporaryDirectory() as tmp, patch.dict(os.environ), patch.object(vault, "PROJECT_ROOT", Path(tmp)):
            os.environ.pop("ODOO_REVOLUT_CONFIG", None)
            path = Path(tmp) / vault.PROJECT_PROFILE
            self.assertIsNone(vault.config_path())
            path.parent.mkdir()
            config = {"database": self.env.cr.dbname, "uuid": params.get_param("database.uuid"),
                      "companies": {str(company): {"environment": "sandbox"}}}
            path.write_text(json.dumps(config))
            self.assertEqual(vault.config_path(), path)
            self.assertEqual(vault.host_profile(self.env, company), {"environment": "sandbox"})
            params.set_param("database.is_neutralized", "True")
            config["companies"][str(company)]["environment"] = "production"
            path.write_text(json.dumps(config))
            with self.assertRaises(UserError):
                vault.host_profile(self.env, company)
            config["database"] = "__probe_only__"
            path.write_text(json.dumps(config))
            with self.assertRaises(UserError):
                vault.host_profile(self.env, company)
            missing = Path(tmp) / "missing-host-profile"
            os.environ["ODOO_REVOLUT_CONFIG"] = str(missing)
            self.assertEqual(vault.config_path(), missing)
            with self.assertRaises(FileNotFoundError):
                vault.host_profile(self.env, company)
            os.environ["ODOO_REVOLUT_CONFIG"] = ""
            with self.assertRaises(UserError):
                vault.config_path()

    def test_guided_connection_and_payment_opt_in(self):
        env = self.env
        company = env.company.id
        params = env["ir.config_parameter"].sudo()
        host = {"database": env.cr.dbname, "uuid": params.get_param("database.uuid"),
                "companies": {str(company): {"environment": "sandbox", "vault_key": Fernet.generate_key().decode()}}}
        account = str(uuid4())
        with NamedTemporaryFile(mode="w") as f, patch.dict(os.environ, ODOO_REVOLUT_CONFIG=f.name), patch.object(
                connect, "call", return_value=[{"id": account}]) as provider:
            json.dump(host, f)
            f.flush()
            wizard = env["revolut.connect"].sudo()
            def apply(purpose, key=False):
                rec = wizard.create({"purpose": purpose, "credential": key})
                self.assertFalse(rec.credential)
                return rec.action_connect()
            self.assertEqual(apply("feed", "read-fixture")["res_model"], "revolut.map.journal")
            self.assertEqual(configuration(env, company)["api_key"], "read-fixture")
            with self.assertRaises(UserError):
                configuration(env, company, "payment")
            apply("payment", "payment-fixture")
            self.assertEqual(configuration(env, company, "payment")["api_key"], "payment-fixture")
            journal = env["account.journal"].search([("type", "=", "bank"), ("company_id", "=", company)], limit=1)
            if not journal:
                journal = env["account.journal"].create({"name": "Draft funding", "code": "DFT", "type": "bank"})
            journal.write({"revolut_usage": "funding", "revolut_account": account})
            savings = journal.copy({"name": "Treasury", "code": "TQA", "revolut_usage": "savings",
                                    "revolut_account": str(uuid4()), "revolut_first_day": "2026-01-01"})
            provider.return_value = []
            apply("treasury", "savings-fixture")
            self.assertEqual(configuration(env, company, "treasury")["api_key"], "savings-fixture")
            self.assertEqual(configuration(env, company)["api_key"], "read-fixture")
            self.assertEqual(provider.call_args.kwargs["params"]["account"], savings.revolut_account)
            provider.return_value = [{"id": account}]
            apply("draft", "draft-fixture")
            self.assertEqual(configuration(env, company, "draft")["api_key"], "draft-fixture")
            with self.assertRaises(UserError):
                configuration(env, company, "payment")
            apply("disable")
            with self.assertRaises(UserError):
                configuration(env, company, "draft")
            with self.assertRaises(UserError):
                configuration(env, company, "payment")
            self.assertTrue(all(c.args[1] == "GET" for c in provider.call_args_list))

    def test_callback_budget_refill_and_isolation(self):
        budget = CallbackBudget(rate=1, burst=2)
        with patch("odoo.addons.revolut_business.webhook.time.monotonic", side_effect=[60, 60, 60, 60, 61]):
            self.assertTrue(budget.admit(("stage", 1)))
            self.assertTrue(budget.admit(("stage", 1)))
            self.assertFalse(budget.admit(("stage", 1)))
            self.assertTrue(budget.admit(("stage", 2)))
            self.assertTrue(budget.admit(("stage", 1)))

    def test_webhook_provider_vector(self):
        body = b'{"data":{"id":"645a7696-22f3-aa47-9c74-cbae0449cc46","new_state":"completed","old_state":"pending","request_id":"app_charges-9f5d5eb3-1e06-46c5-b1c0-3914763e0bcb"},"event":"TransactionStateChanged","timestamp":"2023-05-09T16:36:38.028960Z"}'
        args = ("1683650202360", "v1=bca326fb378d0da7f7c490ad584a8106bab9723d8d9cdd0d50b4c5b3be3837c0",
                "wsk_r59a4HfWVAKycbCaNO1RvgCJec02gRd8")
        self.assertTrue(verified_signal(body, *args, 1683650202360))
        self.assertFalse(verified_signal(body, *args, 1683650602360))
        self.assertFalse(verified_signal(body + b" ", *args, 1683650202360))


@tagged("post_install", "-at_install")
class TestWebhookHTTP(HttpCase):
    def test_signed_json_callback(self):
        company = self.env.company.id
        stamp = str(time.time_ns() // 1000000)
        body = json.dumps({"event": "TransactionCreated", "data": {"id": str(uuid4())}}).encode()
        headers = {"Content-Type": "application/json", "Revolut-Request-Timestamp": stamp,
                   "Revolut-Signature": "v1=" + hmac.digest(b"fixture", b"v1." + stamp.encode() + b"." + body, "sha256").hex()}
        path = f"/revolut/business/events/{company}"
        self.env["ir.config_parameter"].sudo().set_param(parameter(company, "mode"), "webhook")
        legacy = path
        path += "/" + callback_token(self.env, company)
        self.env["ir.config_parameter"].sudo().set_param(parameter(company, "private_callback"), "1")
        with patch("odoo.addons.revolut_business.webhook.configuration", return_value={"api_key": "fixture"}) as vault:
            self.assertEqual(self.url_open(legacy, data=body, headers=headers).status_code, 404)
            self.assertEqual(self.url_open(legacy + "/" + "0" * 64, data=body, headers=headers).status_code, 404)
            with patch("odoo.addons.revolut_business.webhook._callback_budget.admit", return_value=False):
                response = self.url_open(path, data=body, headers=headers)
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers["Retry-After"], "1")
            vault.assert_not_called()
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 204)
            events = self.env["revolut.business.event"].sudo()
            domain = [("transaction", "=", json.loads(body)["data"]["id"])]
            events.search(domain).unlink()
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 204)
            self.assertFalse(events.search(domain))
            self.assertEqual(self.url_open(path, data=body + b" ", headers=headers).status_code, 403)
            params = self.env["ir.config_parameter"].sudo()
            params.set_param(parameter(company, "private_callback"), False)
            self.assertEqual(self.url_open(legacy, data=body, headers=headers).status_code, 204)
            params.set_param(parameter(company, "mode"), "cron")
            vault.reset_mock()
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 404)
            vault.assert_not_called()
