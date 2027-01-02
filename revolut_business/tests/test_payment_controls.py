from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from ..beneficiary import matches
from ..models import integration

CP, DEST = str(uuid4()), str(uuid4())
IBAN = "GB33BUKB20201555555555"


class TestBeneficiaryMatch(TransactionCase):
    def check(self, number, account, clearing="", bic="", currency="GBP", **changes):
        counterparty = {"id": CP, "state": "created", "accounts": [dict({"id": DEST, "currency": "GBP"}, **account)]}
        counterparty.update(changes)
        return matches(counterparty, CP, DEST, currency, number=number, clearing=clearing, bic=bic)

    def test_same_account(self):
        uk = {"account_no": "55555555", "sort_code": "202015"}
        self.assertTrue(self.check(IBAN, {"iban": "GB33 BUKB 2020 1555 5555 55"}))
        self.assertTrue(self.check("55555555", uk, clearing="20-20-15"))
        self.assertTrue(self.check(IBAN, uk))
        self.assertTrue(self.check("55555555", {"iban": IBAN}, clearing="202015"))
        self.assertTrue(self.check("123", {"account_no": "123", "bic": "ABCDEFGHXXX"}, bic="ABCDEFGH"))

    def test_bic_branch_identity(self):
        account = {"account_no": "123", "bic": "TESTGB2L001"}
        self.assertTrue(self.check("123", account, bic="TESTGB2L001"))
        self.assertFalse(self.check("123", account, bic="TESTGB2L002"))
        self.assertFalse(self.check("123", account, bic="TESTGB2L"))

    def test_different_or_ambiguous_account(self):
        uk = {"account_no": "55555555", "sort_code": "202015", "bic": "BUKBGB22"}
        self.assertFalse(self.check(IBAN, {"iban": "FR1420041010050500013M02606"}))
        self.assertFalse(self.check("55555555", uk))
        self.assertFalse(self.check("55555555", uk, clearing="202016"))
        # The BIC must not stand in for a sort code that is known.
        self.assertFalse(self.check("55555555", uk, bic="BUKBGB22"))
        self.assertFalse(self.check("55555555", {"account_no": "55555555"}))
        self.assertFalse(self.check("", {}))
        self.assertFalse(self.check(IBAN, {"type": "revolut"}))

    def test_wrong_counterparty(self):
        good = {"iban": IBAN}
        self.assertTrue(self.check(IBAN, good))
        self.assertFalse(self.check(IBAN, good, id=str(uuid4())))
        self.assertFalse(self.check(IBAN, good, state="deleted"))
        self.assertFalse(self.check(IBAN, good, accounts=None))
        self.assertFalse(self.check(IBAN, dict(good, id=str(uuid4()))))
        self.assertFalse(self.check(IBAN, good, currency="EUR"))


@tagged("post_install", "-at_install")
class TestPaymentControls(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.company_data["company"]
        def user(login, group):
            return new_test_user(cls.env, login, groups=group, company_id=company.id, company_ids=[(6, 0, company.ids)])
        cls.preparer = user("rev-preparer", "account.group_account_manager")
        cls.sender = user("rev-sender", "account.group_account_manager")
        cls.clerk = user("rev-clerk", "account.group_account_invoice")
        cls.journal = cls.company_data["default_journal_bank"].sudo()
        cls.journal.write({"revolut_usage": "funding", "revolut_account": str(uuid4())})
        cls.bank = cls.env["res.partner.bank"].sudo().create({
            "partner_id": cls.partner_a.id, "account_number": IBAN, "allow_out_payment": True})
        cls.mapping = cls.env["revolut.beneficiary"].sudo().create({
            "journal_id": cls.journal.id, "bank_id": cls.bank.id, "counterparty_id": CP, "destination_id": DEST})
        cls.payment = cls.env["account.payment"].sudo().create({
            "journal_id": cls.journal.id, "payment_type": "outbound", "partner_type": "supplier",
            "partner_id": cls.partner_a.id, "partner_bank_id": cls.bank.id, "amount": 12.5,
            "payment_method_line_id": cls.journal.outbound_payment_method_line_ids.filtered(
                lambda line: line.code == "manual")[:1].id})
        cls.payment.action_post()

    def setUp(self):
        super().setUp()
        self.config = {"purpose": "payment", "environment": "production", "signing_pem": "fixture"}
        self.iban = IBAN
        self.post = {"id": str(uuid4()), "state": "pending"}
        self.startPatcher(patch.object(integration, "configuration", side_effect=lambda *args: self.config))
        self.provider = self.startPatcher(patch.object(integration, "call", side_effect=self.respond))

    def respond(self, config, method, path, **kwargs):
        if method == "POST":
            if isinstance(self.post, Exception):
                raise self.post
            return self.post
        if path.startswith("counterparty/"):
            return {"id": CP, "state": "created", "accounts": [
                {"id": DEST, "currency": self.payment.currency_id.name, "iban": self.iban}]}
        if path == "transactions":
            return [self.post]
        return self.post

    def posts(self):
        return [c for c in self.provider.call_args_list if c.args[1] == "POST"]

    def as_user(self, user):
        return self.payment.with_user(user)

    def test_two_people_send_a_payment(self):
        self.as_user(self.preparer).action_revolut_prepare()
        self.assertEqual(self.payment.revolut_prepared_by, self.preparer)
        with self.assertLogs("odoo.addons.revolut_business.audit", "WARNING") as logs, self.assertRaises(UserError):
            self.as_user(self.preparer).action_revolut_send()
        self.assertIn("payment_self_approval_refused", logs.output[0])
        self.assertNotIn(IBAN, "".join(logs.output))
        self.assertFalse(self.posts())
        self.as_user(self.sender).action_revolut_send()
        sent, = self.posts()
        self.assertEqual(sent.args[2], "pay")
        self.assertEqual(sent.kwargs["payload"]["receiver"], {"counterparty_id": CP, "account_id": DEST})
        self.assertEqual(self.payment.revolut_state, "pending")
        self.assertTrue(self.payment.is_sent)
        with self.assertRaises(UserError):
            self.as_user(self.sender).action_revolut_send()
        self.assertEqual(len(self.posts()), 1)

    def test_wrong_beneficiary_is_never_paid(self):
        self.iban = "FR1420041010050500013M02606"
        for action in ("action_revolut_prepare", "action_revolut_draft"):
            with self.assertRaises(UserError):
                getattr(self.as_user(self.preparer), action)()
        self.assertFalse(self.payment.revolut_request)
        # The recipient changes at Revolut between preparation and sending.
        self.iban = IBAN
        self.as_user(self.preparer).action_revolut_prepare()
        self.iban = "FR1420041010050500013M02606"
        with self.assertRaises(UserError):
            self.as_user(self.sender).action_revolut_send()
        self.assertFalse(self.posts())

    def test_unavailable_beneficiary_check_blocks_payment(self):
        for error in (ValueError("Revolut returned HTTP 403"), TimeoutError()):
            self.provider.side_effect = error
            with self.assertRaises(UserError):
                self.as_user(self.preparer).action_revolut_prepare()
        self.assertFalse(self.payment.revolut_request)

    def test_changes_and_expiry_block_sending(self):
        self.as_user(self.preparer).action_revolut_prepare()
        self.payment._record_result({"revolut_prepared": fields.Datetime.now() - timedelta(hours=2)})
        with self.assertRaises(UserError):
            self.as_user(self.sender).action_revolut_send()
        self.payment._record_result({"revolut_prepared": fields.Datetime.now(),
                                     "revolut_payload": dict(self.payment.revolut_payload, amount=99)})
        with self.assertRaises(UserError):
            self.as_user(self.sender).action_revolut_send()
        self.assertFalse(self.posts())

    def test_uncertain_send_is_not_repeated(self):
        self.as_user(self.preparer).action_revolut_prepare()
        self.post = TimeoutError()
        self.as_user(self.sender).action_revolut_send()
        self.assertEqual(self.payment.revolut_state, "check_required")
        self.assertFalse(self.payment.is_sent)
        with self.assertRaises(UserError):
            self.as_user(self.sender).action_revolut_send()
        self.assertEqual(len(self.posts()), 1)
        self.post = {"id": str(uuid4()), "state": "completed"}
        self.as_user(self.sender).action_revolut_refresh()
        self.assertEqual(self.payment.revolut_transaction, self.post["id"])
        self.assertTrue(self.payment.is_sent)
        self.as_user(self.sender).action_revolut_refresh()
        self.assertEqual(self.provider.call_args.args[2], "transaction/" + self.post["id"])

    def test_unsigned_production_key_is_refused(self):
        self.config = {"purpose": "payment", "environment": "production", "signing_pem": ""}
        for action in ("action_revolut_prepare", "action_revolut_draft"):
            with self.assertRaises(UserError):
                getattr(self.as_user(self.preparer), action)()
        self.provider.assert_not_called()

    def pay_bill(self, in_payment_state=None):
        """Pay a bill in full, as Odoo does without ("paid") or with ("in_payment") the Accounting app."""
        if in_payment_state:
            self.startPatcher(patch.object(type(self.env["account.move"]), "_get_invoice_in_payment_state",
                                           lambda move: in_payment_state))
        outstanding = self.env["account.account"].sudo().create({
            "name": "Outstanding", "code": "OUTREV", "account_type": "asset_current", "reconcile": True})
        line = self.payment.payment_method_line_id
        line.payment_account_id = outstanding
        bill = self.init_invoice("in_invoice", partner=self.partner_a, amounts=[100], post=True)
        return self.env["account.payment.register"].sudo().with_context(
            active_model="account.move", active_ids=bill.ids).create({
                "journal_id": self.journal.id, "payment_method_line_id": line.id,
                "partner_bank_id": self.bank.id})._create_payments()

    def assertCannotPrepare(self, payment):
        self.assertFalse(payment.revolut_unsettled)
        for action in ("action_revolut_prepare", "action_revolut_draft"):
            with self.assertRaises(UserError):
                getattr(payment.with_user(self.preparer), action)()
        self.assertFalse(payment.revolut_request)

    def test_bill_payment_in_the_installed_edition(self):
        payment = self.pay_bill()
        payment.with_user(self.preparer).action_revolut_prepare()
        payment.with_user(self.sender).action_revolut_send()
        self.assertEqual(len(self.posts()), 1)

    def test_bill_payment_without_accounting_app(self):
        payment = self.pay_bill("paid")
        self.assertEqual(payment.state, "reconciled")
        payment.with_user(self.preparer).action_revolut_prepare()
        payment.with_user(self.sender).action_revolut_send()
        self.assertEqual(len(self.posts()), 1)
        self.assertTrue(payment.is_sent)
        self.assertFalse(payment.revolut_unsettled)

    def test_bill_payment_with_accounting_app(self):
        payment = self.pay_bill("in_payment")
        self.assertEqual(payment.state, "paid")
        payment.with_user(self.preparer).action_revolut_prepare()
        # Someone records that it was paid another way before it is sent.
        payment.action_validate()
        with self.assertRaises(UserError):
            payment.with_user(self.sender).action_revolut_send()
        self.assertFalse(self.posts())

    def test_settled_payments_cannot_be_prepared(self):
        self.assertTrue(self.payment.revolut_unsettled)
        self.payment.mark_as_sent()
        self.assertCannotPrepare(self.payment)
        self.payment.unmark_as_sent()
        self.payment.action_validate()
        self.assertEqual(self.payment.state, "reconciled")
        self.assertCannotPrepare(self.payment)

    def test_matched_bill_payment_cannot_be_prepared(self):
        payment = self.pay_bill("paid")
        liquidity = payment._seek_for_lines()[0]
        bank_move = self.env["account.move"].sudo().create({"journal_id": self.journal.id, "line_ids": [
            (0, 0, {"account_id": liquidity.account_id.id, "debit": liquidity.credit}),
            (0, 0, {"account_id": self.journal.default_account_id.id, "credit": liquidity.credit})]})
        bank_move.action_post()
        (liquidity + bank_move.line_ids.filtered(lambda l: l.account_id == liquidity.account_id)).reconcile()
        self.assertTrue(payment.is_matched)
        self.assertCannotPrepare(payment)

    def test_mappings_are_limited_to_allowed_companies(self):
        other = self.env["res.company"].sudo().create({"name": "Other Revolut company"})
        stranger = new_test_user(self.env, "rev-stranger", groups="account.group_account_manager",
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        self.assertFalse(self.env["revolut.beneficiary"].with_user(stranger).search([("id", "=", self.mapping.id)]))
        with self.assertRaises(AccessError):
            self.mapping.with_user(stranger).read(["destination_id"])

    def test_clerk_cannot_pay_or_map(self):
        for action in ("prepare", "send", "draft", "refresh"):
            with self.assertRaises(AccessError):
                getattr(self.as_user(self.clerk), "action_revolut_" + action)()
        self.provider.assert_not_called()
        beneficiaries = self.env["revolut.beneficiary"].with_user(self.clerk)
        with self.assertRaises(AccessError):
            beneficiaries.create({"journal_id": self.journal.id, "bank_id": self.bank.id,
                                  "counterparty_id": CP, "destination_id": DEST})
        with self.assertRaises(AccessError):
            beneficiaries.browse(self.mapping.id).read(["destination_id"])

    def test_manager_cannot_forge_payment_records(self):
        payment = self.as_user(self.preparer)
        for values in ({"revolut_state": "prepared"}, {"revolut_prepared_by": self.sender.id}):
            with self.assertRaises(AccessError):
                payment.write(values)
            with self.assertRaises(AccessError):
                payment.create(values)
        with self.assertRaises(AccessError):
            payment.with_context(default_revolut_state="prepared").create({})

    def test_beneficiary_mapping_is_immutable_and_validated(self):
        manager = self.env["revolut.beneficiary"].with_user(self.preparer)
        for values in ({"destination_id": str(uuid4())}, {"verified_number": "X"}):
            with self.assertRaises(ValidationError):
                manager.browse(self.mapping.id).write(values)
        untrusted = self.env["res.partner.bank"].sudo().create({"partner_id": self.partner_a.id, "account_number": "UNTRUSTED1"})
        values = {"journal_id": self.journal.id, "bank_id": untrusted.id, "counterparty_id": CP, "destination_id": DEST}
        with self.assertRaises(ValidationError):
            manager.create(values)
        untrusted.allow_out_payment = True
        with self.assertRaises(ValidationError):
            manager.create(dict(values, destination_id="not-a-uuid"))
        with self.assertLogs("odoo.addons.revolut_business.audit", "INFO") as logs:
            manager.create(values).unlink()
        self.assertIn("beneficiary_mapped", logs.output[0])
        self.assertIn("beneficiary_removed", logs.output[1])
