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
            settings.set_param(integration.parameter(company, "webhook"), "configured")
            with patch.object(integration, "call", side_effect=AssertionError("idle feed called Revolut")):
                lines._cron_revolut_current()
            settings.set_param(integration.parameter(company, "signal"), "verified-event")
            listed.clear()
            tx.update(state="completed", completed_at=fields.Date.today().isoformat() + "T00:01:00Z")
            lines._cron_revolut_current()
            self.assertEqual(len(details), 1)
            first = lines.search(domain)
            self.assertEqual(len(first), 1)
            self.assertAlmostEqual(first.amount, -0.01)
            # Force the next scheduled window to re-deliver the completed transaction.
            state_key = f"revolut_business.current.{journal.id}.{account}.{journal.revolut_first_day}"
            self.env["ir.config_parameter"].sudo().set_param(state_key, "{}")
            listed.append(tx)
            lines._cron_revolut_current()
            self.assertEqual(lines.search(domain).ids, first.ids)
            state = json.loads(settings.get_param(state_key))
            state["cursor"] = (fields.Datetime.now() - timedelta(hours=7)).isoformat()
            settings.set_param(state_key, json.dumps(state))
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

    def test_draft_is_reserved_once_and_never_marked_sent(self):
        from odoo.exceptions import UserError
        from ..client import call

        journal = self.company_data["default_journal_bank"]
        payment = self.env["account.payment"].sudo().create({
            "journal_id": journal.id, "payment_type": "outbound",
            "partner_type": "supplier", "partner_id": self.partner_a.id, "amount": 1,
        })
        cfg = {"purpose": "draft", "environment": "sandbox"}
        data = {"amount": 1, "currency": "EUR", "account_id": str(uuid4()),
                "receiver": {"counterparty_id": str(uuid4()), "account_id": str(uuid4())}, "reference": "QA"}
        with self.assertRaises(ValueError):
            call(cfg, "POST", "pay", payload=data)
        original_state = payment.state
        with patch.object(integration, "configuration", return_value=cfg), patch.object(
                type(payment), "_payload", side_effect=lambda rid, **kw: dict(data, request_id=rid)), patch.object(
                type(payment), "_verify_beneficiary"), patch.object(
                integration, "call", return_value={"id": "123"}) as provider:
            payment.action_revolut_draft()
            provider.assert_not_called()
            with self.assertRaises(UserError):
                payment.action_revolut_draft()
            payment._submit_reserved_draft(payment.revolut_request)
            payment._submit_reserved_draft(payment.revolut_request)
            provider.assert_called_once_with(cfg, "POST", "payment-drafts",
                payload={"title": f"Odoo {payment.revolut_request}", "payments": [data]})
            self.assertEqual(payment.revolut_draft_id, "123")
            self.assertFalse(payment.is_sent)
            self.assertEqual(payment.state, original_state)
            with self.assertRaises(UserError):
                payment.action_revolut_send()
            # A new payment whose provider response was lost stays reserved.
            other = payment.copy()
            other.action_revolut_draft()
            provider.side_effect = TimeoutError()
            other._submit_reserved_draft(other.revolut_request)
            self.assertEqual(other.revolut_state, "draft_check_required")
            with self.assertRaises(UserError):
                other.action_revolut_draft()

    def test_registered_supplier_draft_uses_verified_beneficiary(self):
        journal = self.company_data["default_journal_bank"].sudo()
        funding, counterparty, destination = [str(uuid4()) for _ in range(3)]
        journal.write({"revolut_usage": "funding", "revolut_account": funding})
        bank = self.env["res.partner.bank"].sudo().create({
            "partner_id": self.partner_a.id, "acc_number": "DRAFTTEST0001", "allow_out_payment": True})
        self.env["revolut.beneficiary"].sudo().create({
            "journal_id": journal.id, "bank_id": bank.id, "counterparty_id": counterparty,
            "destination_id": destination})
        payment = self.env["account.payment"].sudo().create({
            "journal_id": journal.id, "payment_type": "outbound", "partner_type": "supplier",
            "partner_id": self.partner_a.id, "partner_bank_id": bank.id, "amount": 12.50,
            "payment_method_line_id": journal.outbound_payment_method_line_ids.filtered(
                lambda line: line.code == "manual")[:1].id})
        payment.action_post()
        original_state = payment.state

        def response(config, method, path, **kwargs):
            if method == "POST":
                return {"id": str(uuid4())}
            self.assertEqual(path, "counterparty/" + counterparty)
            return {"id": counterparty, "state": "created", "accounts": [
                {"id": destination, "currency": payment.currency_id.name, "iban": "DRAFTTEST0001"}]}

        with patch.object(integration, "configuration", return_value={"purpose": "draft", "environment": "sandbox"}), patch.object(
                integration, "call", side_effect=response) as provider:
            payment.action_revolut_draft()
            payment._submit_reserved_draft(payment.revolut_request)
            sent, = provider.call_args.kwargs["payload"]["payments"]
            self.assertEqual(sent["receiver"], {"counterparty_id": counterparty, "account_id": destination})
            self.assertEqual((sent["account_id"], sent["amount"]), (funding, 12.50))
            self.assertEqual(payment.state, original_state)
            self.assertFalse(payment.is_sent)
