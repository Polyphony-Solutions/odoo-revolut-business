import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged

from ..models import integration


@tagged("post_install", "-at_install")
class TestCurrentFeed(AccountTestInvoicingCommon):
    def test_pending_then_completed_then_replayed(self):
        journal = self.company_data["default_journal_bank"].sudo()
        account, transaction, leg = (str(uuid4()) for _ in range(3))
        journal.write({"revolut_usage": "funding", "revolut_current_feed": True,
                       "revolut_account": account, "revolut_first_day": fields.Date.today() - timedelta(days=1)})
        currency = (journal.currency_id or journal.company_id.currency_id).name
        tx = {"id": transaction, "state": "pending", "type": "transfer",
              "legs": [{"leg_id": leg, "account_id": account, "currency": currency, "amount": -0.01}]}
        listed = [tx]
        details = []

        def response(config, method, path, **kwargs):
            self.assertEqual(method, "GET")
            if path == "accounts":
                return [{"id": account, "currency": currency, "account_type": "current"}]
            if path == "transactions":
                return listed
            self.assertEqual(path, "transaction/" + transaction)
            details.append(path)
            return tx

        lines = self.env["account.bank.statement.line"].sudo()
        domain = [("journal_id", "=", journal.id), ("revolut_leg_key", "=", f"{account}/{transaction}/{leg}")]
        with patch.object(integration, "configuration", return_value={}), patch.object(integration, "call", side_effect=response):
            lines._cron_revolut_current()
            self.assertFalse(lines.search(domain))
            settings = self.env["ir.config_parameter"].sudo()
            company = journal.company_id.id
            settings.set_str(integration.parameter(company, "webhook"), "configured")
            with patch.object(integration, "call", side_effect=AssertionError("idle feed called Revolut")):
                lines._cron_revolut_current()
            settings.set_str(integration.parameter(company, "signal"), "verified-event")
            listed.clear()
            tx.update(state="completed", completed_at=fields.Date.today().isoformat() + "T00:01:00Z")
            lines._cron_revolut_current()
            self.assertEqual(len(details), 1)
            first = lines.search(domain)
            self.assertEqual(len(first), 1)
            self.assertAlmostEqual(first.amount, -0.01)
            # Force the next scheduled window to re-deliver the completed transaction.
            state_key = f"revolut_business.current.{journal.id}.{account}.{journal.revolut_first_day}"
            self.env["ir.config_parameter"].sudo().set_str(state_key, "{}")
            listed.append(tx)
            lines._cron_revolut_current()
            self.assertEqual(lines.search(domain).ids, first.ids)
            state = json.loads(settings.get_str(state_key))
            state["cursor"] = (fields.Datetime.now() - timedelta(hours=7)).isoformat()
            settings.set_str(state_key, json.dumps(state))
            with patch.object(integration, "call", side_effect=response) as catchup:
                lines._cron_revolut_current()
                self.assertTrue(catchup.called)
            self.assertEqual(lines.search(domain).ids, first.ids)

    def test_map_verified_account(self):
        from ..models import connect

        journal = self.company_data["default_journal_bank"].sudo()
        account = str(uuid4())
        accounts = [{"id": account, "name": "Fixture", "account_type": "current",
                     "currency": (journal.currency_id or journal.company_id.currency_id).name}]
        env = journal.with_company(journal.company_id).env
        with patch.object(connect, "configuration", return_value={}), patch.object(connect, "call", return_value=accounts):
            action = env["revolut.connect"].create({"purpose": "map"}).action_connect()
            mapping = env[action["res_model"]].browse(action["res_id"])
            option = env["revolut.account.choice"].search([("mapping_id", "=", mapping.id)])
            mapping.write({"journal_id": journal.id, "choice_id": option.id, "first_day": fields.Date.today()})
            self.assertEqual(mapping.action_map()["res_id"], journal.id)
            self.assertTrue(journal.revolut_current_feed)
            self.assertEqual(journal.revolut_account, account)
