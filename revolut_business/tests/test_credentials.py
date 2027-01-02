import base64
import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.modules.neutralize import get_neutralization_queries
from odoo.tests import TransactionCase, new_test_user

from .. import client, vault
from ..models import connect


class TestClient(TransactionCase):
    def setUp(self):
        super().setUp()
        self.key = Ed25519PrivateKey.generate()
        pem = self.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        self.config = {"environment": "production", "purpose": "payment", "api_key": "fixture", "signing_pem": pem}

    def call(self, *args, status=200, config=None, **kwargs):
        response = SimpleNamespace(status_code=status, json=lambda: {"ok": True})
        with patch.object(client.requests.Session, "send", return_value=response) as send:
            try:
                result = client.call(config or self.config, *args, **kwargs)
            finally:
                self.send = send
        return result

    def test_signed_request_goes_to_the_fixed_host(self):
        self.assertEqual(self.call("POST", "pay", payload={"amount": 1}), {"ok": True})
        request = self.send.call_args.args[0]
        self.assertEqual(request.url, "https://b2b.revolut.com/api/1.0/pay")
        stamp = request.headers["Revolut-Api-Timestamp"]
        # verify() raises if the signature does not cover this exact request.
        self.key.public_key().verify(base64.b64decode(request.headers["Revolut-Api-Signature"]),
                                     (stamp + "POST/api/1.0/pay").encode() + b'{"amount":1}')
        self.assertFalse(self.send.call_args.kwargs["allow_redirects"])
        self.assertTrue(self.send.call_args.kwargs["timeout"])

    def test_signature_covers_the_query(self):
        self.call("GET", "transactions", params={"count": 1})
        request = self.send.call_args.args[0]
        self.key.public_key().verify(base64.b64decode(request.headers["Revolut-Api-Signature"]),
                                     (request.headers["Revolut-Api-Timestamp"] + "GET/api/1.0/transactionscount=1").encode())

    def test_unsigned_production_write_is_refused(self):
        unsigned = dict(self.config, signing_pem="")
        with self.assertRaises(ValueError):
            self.call("POST", "pay", config=unsigned, payload={})
        self.send.assert_not_called()
        self.call("POST", "pay", config=dict(unsigned, environment="sandbox"), payload={})
        self.assertNotIn("Revolut-Api-Signature", self.send.call_args.args[0].headers)

    def test_each_key_has_one_write_operation(self):
        for purpose, method, path in (("feed", "POST", "pay"), ("treasury", "POST", "payment-drafts"),
                                      ("draft", "POST", "pay"), ("payment", "POST", "payment-drafts"),
                                      ("payment", "DELETE", "pay")):
            with self.assertRaises(ValueError):
                self.call(method, path, config=dict(self.config, purpose=purpose), payload={})
            self.send.assert_not_called()

    def test_error_hides_the_provider_response(self):
        for status in (302, 401, 500):
            with self.assertRaisesRegex(ValueError, f"^Revolut returned HTTP {status}$"):
                self.call("GET", "accounts", status=status)


class TestVault(TransactionCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.company.id
        self.params = self.env["ir.config_parameter"].sudo()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.startPatcher(patch.dict(os.environ, ODOO_REVOLUT_CONFIG=str(self.root / "host.json")))
        self.startPatcher(patch.object(vault, "PROJECT_ROOT", self.root))
        self.profile = {"environment": "production", "vault_key": Fernet.generate_key().decode()}
        self.save()

    def save(self, path=None):
        path = path or self.root / "host.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"database": self.env.cr.dbname, "uuid": self.params.get_param("database.uuid"),
                                    "companies": {str(self.company): self.profile}}))

    def wizard(self, purpose="feed", **values):
        return self.env["revolut.connect"].sudo().create(dict({"purpose": purpose}, **values))

    def connect(self, purpose, accounts=None, **values):
        with patch.object(connect, "call", return_value=accounts or [{"id": "account"}]) as provider:
            self.wizard(purpose, **values).action_connect()
        return provider

    def test_neutralization_clears_saved_and_unfinished_credentials(self):
        other = self.env["res.company"].create({"name": "Other company"})
        wizard = self.wizard(credential="unfinished-fixture")
        self.assertTrue(wizard.sealed)
        keys = []
        for company in (self.company, other.id):
            for purpose in vault.PURPOSES:
                vault.store(self.env, company, purpose, wizard.sealed, fields.Date.today())
                keys.extend(vault.parameter(company, suffix) for suffix in (purpose, purpose + "_expires"))
        mode = vault.parameter(self.company, "mode")
        self.params.set_param(mode, "webhook")
        self.env.flush_all()
        self.assertEqual(self.params.search_count([("key", "in", keys)]), len(keys))
        queries = list(get_neutralization_queries(["revolut_business"]))
        self.assertTrue(queries)
        for _ in range(2):
            for query in queries:
                self.env.cr.execute(query)
            self.env.invalidate_all()
            self.assertFalse(wizard.sealed)
            self.assertFalse(self.params.search_count([("key", "in", keys)]))
            self.assertEqual(self.params.search([("key", "=", mode)]).value, "webhook")

    def test_rotation_reencrypts_saved_credentials(self):
        self.connect("feed", credential="feed-key")
        stored = vault.parameter(self.company, "feed")
        before = self.params.get_param(stored)
        self.assertNotIn("feed-key", before)
        old = self.profile["vault_key"]
        self.profile["vault_key"] = Fernet.generate_key().decode()
        self.save()
        with self.assertRaises(UserError):
            vault.configuration(self.env, self.company)
        self.profile["vault_key_previous"] = old
        self.save()
        self.assertEqual(vault.configuration(self.env, self.company)["api_key"], "feed-key")
        self.wizard("rotate").action_connect()
        self.assertNotEqual(self.params.get_param(stored), before)
        del self.profile["vault_key_previous"]
        self.save()
        self.assertEqual(vault.configuration(self.env, self.company)["api_key"], "feed-key")

    def test_text_parameters_read_as_booleans(self):
        for value, expected in (("True", True), ("true", True), ("1", True), ("False", False), ("false", False),
                                ("0", False), ("unclear", False), (False, False)):
            self.params.set_param(vault.PROJECT_PRODUCTION_OPT_IN, value)
            self.assertIs(vault.flag(self.env, vault.PROJECT_PRODUCTION_OPT_IN), expected, value)

    def test_credential_is_bound_to_its_purpose(self):
        self.connect("feed", credential="feed-key")
        self.params.set_param(vault.parameter(self.company, "payment"),
                            self.params.get_param(vault.parameter(self.company, "feed")))
        with self.assertRaises(UserError):
            vault.configuration(self.env, self.company, "payment")

    def test_git_profile_refuses_production_without_opt_in(self):
        del os.environ["ODOO_REVOLUT_CONFIG"]
        self.save(self.root / vault.PROJECT_PROFILE)
        with self.assertRaises(UserError):
            vault.host_profile(self.env, self.company)
        self.params.set_param(vault.PROJECT_PRODUCTION_OPT_IN, "True")
        self.assertEqual(vault.host_profile(self.env, self.company), self.profile)

    def test_unsigned_production_payment_key_is_not_saved(self):
        self.connect("feed", credential="feed-key")
        for purpose in ("payment", "draft"):
            with self.assertRaises(UserError):
                self.connect(purpose, credential="other-key")
            self.assertFalse(self.params.get_param(vault.parameter(self.company, purpose)))
        provider = self.connect("payment", credential="other-key", signing_key="fixture")
        self.assertIn("counterparties", [c.args[2] for c in provider.call_args_list])
        self.assertEqual(vault.configuration(self.env, self.company, "payment")["signing_pem"], "fixture")

    def test_feed_key_cannot_be_reused_for_payments(self):
        self.connect("feed", credential="same-key")
        with self.assertRaises(UserError):
            self.connect("payment", credential="same-key", signing_key="fixture")
        self.assertFalse(self.params.get_param(vault.parameter(self.company, "payment")))

    def test_expiry_warning(self):
        today = fields.Date.today()
        company = self.env.company
        logger = "odoo.addons.revolut_business.audit"
        for days, label in ((10, "EXPIRES SOON"), (-1, "EXPIRED"), (90, "expires")):
            self.connect("feed", credential="feed-key", expires=today + timedelta(days=days))
            shown = self.env["res.config.settings"].sudo().create({}).revolut_credentials
            self.assertIn(f"{label} {today + timedelta(days=days)}", shown)
            self.assertNotIn("feed-key", shown)
            if days <= 30:
                with self.assertLogs(logger, "WARNING") as logs:
                    company._cron_revolut_key_expiry()
                self.assertIn("key_expiring", logs.output[0])
            else:
                with self.assertNoLogs(logger, "WARNING"):
                    company._cron_revolut_key_expiry()
        self.connect("feed", credential="feed-key")
        self.assertIn("no expiry recorded", self.env["res.config.settings"].sudo().create({}).revolut_credentials)

    def test_plaintext_host_key_is_reported(self):
        self.profile["api_key"] = "plaintext-key"
        self.save()
        shown = self.env["res.config.settings"].sudo().create({}).revolut_credentials
        self.assertIn("unencrypted", shown)
        self.assertNotIn("plaintext-key", shown)
        with self.assertLogs("odoo.addons.revolut_business.audit", "WARNING") as logs:
            self.env.company._cron_revolut_key_expiry()
        self.assertIn("plaintext_host_key", logs.output[0])
        self.assertNotIn("plaintext-key", logs.output[0])

    def test_connection_change_is_logged_without_the_key(self):
        with self.assertLogs("odoo.addons.revolut_business.audit", "INFO") as logs:
            self.connect("feed", credential="feed-key")
        self.assertIn("connection_changed", logs.output[0])
        self.assertNotIn("feed-key", "".join(logs.output))

    def test_only_settings_administrators_configure(self):
        manager = new_test_user(self.env, "rev-manager", groups="account.group_account_manager")
        for model in ("revolut.connect", "revolut.map.journal", "revolut.account.choice"):
            self.assertFalse(self.env[model].with_user(manager).has_access("create"), model)
        with self.assertRaises(AccessError):
            self.env["revolut.connect"].with_user(manager).create({"purpose": "feed", "credential": "x"})
        for model in ("revolut.business.event", "revolut.webhook.receipt"):
            self.assertFalse(self.env[model].with_user(manager).has_access("read"), model)

    def test_reserved_wizard_values(self):
        with self.assertRaises(AccessError):
            self.wizard(sealed="forged")
        with self.assertRaises(AccessError):
            self.env["revolut.connect"].sudo().with_context(default_credential="x").create({})
        with self.assertRaises(UserError):
            self.wizard(signing_key="pem only")
        other = self.env["res.company"].sudo().create({"name": "Other Revolut company"})
        with self.assertRaises(AccessError):
            self.wizard(company_id=other.id)
