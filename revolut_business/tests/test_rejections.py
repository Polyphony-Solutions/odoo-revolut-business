import hmac
import json
import time
from unittest.mock import patch
from uuid import uuid4

from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged

from .. import webhook
from ..vault import callback_token, parameter

LOGGER = "odoo.addons.revolut_business.audit"


@tagged("post_install", "-at_install")
class TestWebhookRejections(HttpCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.company.id
        self.params = self.env["ir.config_parameter"].sudo()
        self.params.set_param(parameter(self.company, "mode"), "webhook")
        self.legacy = f"/revolut/business/events/{self.company}"
        self.path = f"{self.legacy}/{callback_token(self.env, self.company)}"
        self.startPatcher(patch.object(webhook, "_callback_budget", webhook.CallbackBudget()))
        self.startPatcher(patch.object(webhook, "_log_budget", webhook.CallbackBudget()))
        self.secret = self.startPatcher(patch.object(webhook, "configuration", return_value={"api_key": "fixture"}))

    def send(self, path=None, event=None, age=0, secret=b"fixture", content="application/json", **headers):
        body = json.dumps(event or {"event": "TransactionCreated", "data": {"id": str(uuid4())}}).encode()
        stamp = str(time.time_ns() // 1000000 - age * 1000)
        signature = "v1=" + hmac.digest(secret, b"v1." + stamp.encode() + b"." + body, "sha256").hex()
        values = {"Content-Type": content, "Revolut-Request-Timestamp": stamp, "Revolut-Signature": signature}
        values.update(headers)
        return self.url_open(path or self.path, data=body, headers=values).status_code

    def assertRejected(self, status, reason, **kwargs):
        with self.assertLogs(LOGGER, "WARNING") as logs:
            self.assertEqual(self.send(**kwargs), status)
        self.assertIn(f"reason='{reason}'", logs.output[0])
        self.assertNotIn(callback_token(self.env, self.company), logs.output[0])

    def test_rejections_are_logged(self):
        self.assertRejected(403, "stale_or_malformed_headers", age=600)
        self.assertRejected(403, "stale_or_malformed_headers", **{"Revolut-Signature": "v1=short"})
        self.assertRejected(403, "invalid_signature_or_event", secret=b"wrong")
        self.assertRejected(403, "invalid_signature_or_event", event={"event": "Other", "data": {"id": str(uuid4())}})
        self.assertRejected(403, "invalid_signature_or_event", event={"event": "TransactionCreated", "data": {"id": "x"}})
        self.assertRejected(404, "wrong_callback_token", path=f"{self.legacy}/{'0' * 64}")
        self.assertRejected(404, "unknown_company", path="/revolut/business/events/2147483648")
        self.assertRejected(404, "unknown_company", path="/revolut/business/events/2147483647")
        self.assertRejected(415, "content_type", content="text/plain")
        self.secret.side_effect = UserError("missing")
        self.assertRejected(403, "signing_secret_unavailable")
        self.assertFalse(self.env["revolut.business.event"].sudo().search([("company_id", "=", self.company)]))

    def test_legacy_url_is_rate_limited_per_sender(self):
        webhook._callback_budget = webhook.CallbackBudget(rate=0.001, burst=2)
        self.assertEqual(self.send(self.legacy), 204)
        self.assertEqual(self.send(self.legacy), 204)
        self.assertRejected(429, "rate_limited", path=self.legacy)
        # Flooding the guessable URL leaves the private URL available.
        self.assertEqual(self.send(), 204)

    def test_log_flood_is_limited(self):
        webhook._log_budget = webhook.CallbackBudget(rate=0.001, burst=2)
        with self.assertLogs(LOGGER, "WARNING") as logs:
            for _attempt in range(4):
                self.assertEqual(self.send(age=600), 403)
        self.assertEqual(len(logs.output), 2)
