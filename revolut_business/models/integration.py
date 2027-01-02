import json
import logging
from datetime import date, datetime, time, timedelta
from uuid import UUID, uuid4

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from .feed_settings import feed_mode, treasury_only
from ..audit import security_event
from ..beneficiary import matches
from ..client import call
from ..treasury import statement_values


from ..vault import config_path, configuration, parameter, require_signing, treasury_purpose


class Payment(models.Model):
    _inherit = "account.payment"

    revolut_request = fields.Char(copy=False, readonly=True)
    revolut_state = fields.Char(copy=False, readonly=True)
    revolut_transaction = fields.Char(copy=False, readonly=True)
    revolut_prepared = fields.Datetime(copy=False, readonly=True)
    revolut_prepared_by = fields.Many2one("res.users", string="Prepared by", copy=False, readonly=True)
    revolut_payload = fields.Json(copy=False, readonly=True, groups="base.group_system")

    revolut_draft_id = fields.Char(string="Revolut draft ID", copy=False, readonly=True)
    revolut_draft_enabled = fields.Boolean(compute="_compute_draft_enabled", groups="account.group_account_manager")

    revolut_unsettled = fields.Boolean(compute="_compute_revolut_unsettled")

    @api.depends("state", "is_sent", "is_matched", "reconciled_bill_ids")
    def _compute_revolut_unsettled(self):
        """Registered payments whose money has not moved yet.

        Odoo 20 normally calls these "paid" and uses "reconciled" once they are settled. Without the
        Accounting app, paying a bill in full marks the payment "reconciled" straight away, so only there
        an unmatched bill payment still counts. Elsewhere "reconciled" can mean that a user settled it by hand.
        """
        settled_on_registration = self.env["account.move"]._get_invoice_in_payment_state() == "paid"
        for payment in self:
            payment.revolut_unsettled = not payment.is_sent and not payment.is_matched and (
                payment.state == "paid"
                or (payment.state == "reconciled" and settled_on_registration and bool(payment.reconciled_bill_ids)))

    def _compute_draft_enabled(self):
        params = self.env["ir.config_parameter"].sudo()
        for payment in self:
            payment.revolut_draft_enabled = bool(params.get_str(parameter(payment.company_id.id, "draft")))

    def _check_protected(self, vals):
        if any(field.startswith("revolut_") for field in vals):
            raise AccessError(_("Revolut records can only be updated by a payment action."))

    @api.model_create_multi
    def create(self, vals_list):
        if any(key.startswith("default_revolut_") for key in self.env.context):
            raise AccessError(_("Revolut defaults are reserved for payment actions."))
        for vals in vals_list:
            self._check_protected(vals)
        return super().create(vals_list)

    def write(self, vals):
        self._check_protected(vals)
        return super().write(vals)

    def _record_result(self, values):
        # The caller has checked access to the payment. Only these internal actions
        # supply values, including the archived beneficiary and request identity.
        super(Payment, self.sudo()).write(values)

    def _authorise(self, purpose="payment"):
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group("account.group_account_manager"):
            raise AccessError(_("Only an Accounting administrator may release Revolut payments."))
        self.env.cr.execute("SELECT id FROM account_payment WHERE id = %s FOR UPDATE", [self.id])
        self.invalidate_recordset()
        config = configuration(self.env, self.company_id.id, purpose)
        if purpose != "feed":
            require_signing(config)
        return config

    def _log_payment(self, event, **details):
        security_event(event, user=self.env.uid, company=self.company_id.id, payment=self.id,
                       request=self.revolut_request, **details)

    def _verify_beneficiary(self, config, payload):
        """Read the recipient back from Revolut and compare it with the trusted Odoo bank account."""
        receiver, bank = payload["receiver"], self.partner_bank_id
        try:
            counterparty = call(config, "GET", "counterparty/" + receiver["counterparty_id"])
            verified = matches(counterparty, receiver["counterparty_id"], receiver["account_id"], payload["currency"],
                               number=bank.sanitized_account_number, clearing=bank.clearing_number, bic=bank.bank_bic)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._log_payment("beneficiary_check_failed", level=logging.WARNING)
            raise UserError(_("Revolut could not confirm the beneficiary. Check that this key has Counterparties read permission.")) from None
        if not verified:
            self._log_payment("beneficiary_mismatch", level=logging.WARNING)
            raise UserError(_("The Revolut beneficiary does not match the trusted bank account on this payment. "
                              "Check the IBAN, or the account number with its clearing number (UK sort code), "
                              "the currency and both mapped Revolut IDs."))

    def _payload(self, request_id):
        bank = self.partner_bank_id
        if (not self.revolut_unsettled or self.payment_type != "outbound" or self.amount <= 0
                or self.payment_method_line_id.code != "manual" or not bank.allow_out_payment
                or bank.partner_id.commercial_partner_id != self.partner_id.commercial_partner_id):
            raise UserError(_("Select a registered, unsent manual outgoing payment and a trusted bank account belonging to the payee."))
        journal = self.journal_id
        recipient = journal.revolut_beneficiaries.filtered(lambda item: item.bank_id == bank)
        if (journal.revolut_usage != "funding" or not recipient
                or (journal.currency_id or self.company_id.currency_id) != self.currency_id
                or recipient.verified_number != bank.sanitized_account_number):
            raise UserError(_("Verify the funding currency and beneficiary bank mapping."))
        return {"request_id": request_id, "account_id": journal.revolut_account,
                "receiver": {"counterparty_id": str(UUID(recipient.counterparty_id)),
                             "account_id": str(UUID(recipient.destination_id))},
                "amount": self.currency_id.round(self.amount), "currency": self.currency_id.name,
                "reference": self.memo or self.name}

    def action_revolut_draft(self):
        cfg = self._authorise("draft")
        if self.revolut_request:
            raise UserError(_("A Revolut instruction already exists. Check its recorded status."))
        request_id = str(uuid4())
        payment = self._payload(request_id)
        self._verify_beneficiary(cfg, payment)
        del payment["request_id"]
        payload = {"title": f"Odoo {request_id}", "payments": [payment]}
        self._record_result({"revolut_request": request_id, "revolut_state": "draft_check_required",
                             "revolut_prepared": fields.Datetime.now(), "revolut_prepared_by": self.env.uid,
                             "revolut_payload": payload})
        self._log_payment("draft_requested")
        # Commit the unique local claim before the bank call. The draft API provides
        # no idempotency key. An interrupted callback must never replay the POST.
        registry, uid, payment_id = self.env.registry, self.env.uid, self.id
        company_id = self.company_id.id

        @self.env.cr.postcommit.add
        def create_draft():
            with registry.cursor() as cr:
                env = api.Environment(cr, uid, {"allowed_company_ids": [company_id]})
                env["account.payment"].browse(payment_id)._submit_reserved_draft(request_id)

    def _submit_reserved_draft(self, request_id):
        cfg = self._authorise("draft")
        if self.revolut_state != "draft_check_required" or self.revolut_request != request_id:
            return
        payload = self.sudo().revolut_payload
        current = self._payload(request_id)
        del current["request_id"]
        if current != payload["payments"][0]:
            return
        try:
            result = call(cfg, "POST", "payment-drafts", payload=payload)
            draft_id = result["id"]
            if not isinstance(draft_id, str) or not draft_id.strip():
                raise ValueError("Missing draft ID")
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._log_payment("draft_uncertain", level=logging.WARNING, error=type(error).__name__)
            self.message_post(body=_("Check Revolut drafts for the recorded Odoo request before taking further action."))
            return
        self._record_result({"revolut_draft_id": draft_id, "revolut_state": "awaiting_submission_in_revolut"})
        self._log_payment("draft_created")
        self.message_post(body=_("Draft created. Review the beneficiary, amount and currency in Revolut Business."))

    def action_revolut_prepare(self):
        cfg = self._authorise()
        if self.revolut_request:
            raise UserError(_("A Revolut instruction already exists."))
        request_id = str(uuid4())
        payload = self._payload(request_id)
        self._verify_beneficiary(cfg, payload)
        self._record_result({"revolut_request": request_id, "revolut_payload": payload,
                             "revolut_prepared": fields.Datetime.now(), "revolut_prepared_by": self.env.uid,
                             "revolut_state": "prepared"})
        self._log_payment("payment_prepared")
        self.message_post(body=_("Revolut payment prepared."))

    def action_revolut_send(self):
        cfg = self._authorise()
        if (self.revolut_state != "prepared" or not self.revolut_prepared
                or fields.Datetime.now() - self.revolut_prepared > timedelta(hours=1)):
            raise UserError(_("This instruction cannot be sent. Check its request ID in Revolut."))
        if not self.revolut_prepared_by or self.revolut_prepared_by.id == self.env.uid:
            self._log_payment("payment_self_approval_refused", level=logging.WARNING)
            raise UserError(_("A different Accounting administrator must send this payment."))
        payload = self._payload(self.revolut_request)
        if payload != self.sudo().revolut_payload:
            raise UserError(_("The payment details have changed since preparation."))
        self._verify_beneficiary(cfg, payload)
        try:
            result = call(cfg, "POST", "pay", payload=payload)
            tx = str(UUID(result["id"]))
            state = result["state"]
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._record_result({"revolut_state": "check_required"})
            self._log_payment("payment_uncertain", level=logging.WARNING, error=type(error).__name__)
            self.message_post(body=_("Revolut submission requires verification. Check the request ID before further action."))
            return
        self._record_result({"revolut_transaction": tx, "revolut_state": state})
        self._log_payment("payment_sent", state=state, prepared_by=self.revolut_prepared_by.id)
        if state in ("created", "pending", "completed"):
            self.mark_as_sent()
        self.message_post(body=_("Revolut submission recorded."))

    def action_revolut_refresh(self):
        cfg = self._authorise("feed")
        if self.revolut_state in ("draft_check_required", "awaiting_submission_in_revolut"):
            raise UserError(_("Review this draft in Revolut Business."))
        if not self.revolut_request:
            raise UserError(_("Prepare the payment first."))
        if self.revolut_transaction:
            tx = call(cfg, "GET", "transaction/" + str(UUID(self.revolut_transaction)))
        else:
            start = self.revolut_prepared - timedelta(minutes=1)
            matches = call(cfg, "GET", "transactions", params={
                "request_id": self.revolut_request, "from": start.isoformat() + "Z",
                "to": (start + timedelta(days=2)).isoformat() + "Z"})
            if len(matches) != 1:
                raise UserError(_("No unique Revolut transaction was found for this request."))
            tx = matches[0]
        self._record_result({"revolut_transaction": str(UUID(tx["id"])), "revolut_state": tx["state"]})
        if tx["state"] in ("created", "pending", "completed"):
            self.mark_as_sent()


class TreasuryLine(models.Model):
    _inherit = "account.bank.statement.line"

    revolut_leg_key = fields.Char(copy=False, index=True)
    _revolut_leg_unique = models.Constraint("UNIQUE(revolut_leg_key)", "This Revolut leg already exists.")

    @api.model
    def _cron_revolut_treasury(self):
        if config_path() is None:
            return
        journals = self.env["account.journal"].search([("revolut_usage", "=", "savings")])
        for journal in journals:
            self.with_company(journal.company_id)._sync_journal(journal)

    def _sync_journal(self, journal):
        if journal._revolut_start():
            return self._sync_current(journal)
        purpose = treasury_purpose(self.env, journal.company_id.id)
        cfg = configuration(self.env, journal.company_id.id, purpose)
        currency = (journal.currency_id or journal.company_id.currency_id).name
        if purpose == "treasury" or treasury_only(self.env, journal.company_id.id):
            account = journal.revolut_account
            if not account:
                raise UserError(_("Verify and map the Treasury account before starting its feed."))
        else:
            account = self._treasury_account(journal, cfg, currency)
        cutover = journal.revolut_first_day
        settings = self.env["ir.config_parameter"].sudo()
        key = f"revolut_business.next_day.{journal.id}.{account}.{cutover}"
        day = date.fromisoformat(settings.get_str(key, cutover.isoformat()))
        today = fields.Date.today()
        for _day in range(7):
            if day >= today:
                break
            following = day + timedelta(days=1)
            rows = call(cfg, "GET", "transactions", params={"account": account, "from": day.isoformat(),
                        "to": following.isoformat(), "count": 1000})
            if not isinstance(rows, list) or len(rows) >= 1000:
                raise UserError(_("Treasury returned an incomplete day. Review the feed before advancing."))
            for tx in rows:
                if tx["state"] in ("declined", "failed", "reverted"):
                    continue
                if tx["state"] != "completed":
                    return
                self._import_completed(journal, tx, account, currency)
            day = following
            settings.set_str(key, day.isoformat())

    def _treasury_account(self, journal, cfg, currency):
        reference = journal.revolut_interest_transaction
        if reference:
            tx = call(cfg, "GET", "transaction/" + str(UUID(reference)))
            legs = [leg for leg in tx.get("legs", [])
                    if leg.get("currency") == currency and leg.get("amount", 0) > 0]
            if (tx.get("id") != reference or tx.get("state") != "completed"
                    or tx.get("type") != "interest" or len(legs) != 1):
                raise UserError(_("Verify a completed interest credit with exactly one positive leg in the journal currency."))
            account = str(UUID(legs[0]["account_id"]))
            if journal.revolut_account and journal.revolut_account != account:
                raise UserError(_("The verified interest credit belongs to a different Revolut account."))
            if not journal.revolut_account:
                journal.revolut_account = account
            return account

        accounts = call(cfg, "GET", "accounts", params={"account_type": "savings"})
        if any(a["id"] == journal.revolut_account and a["currency"] == currency for a in accounts):
            return journal.revolut_account
        raise UserError(_("Enter a verified interest transaction ID for this unlisted savings account."))

    def _import_completed(self, journal, tx, account, currency):
        if not journal._revolut_eligible(tx):
            return
        for values in statement_values(tx, account, currency):
            identity = values["revolut_leg_key"]
            existing = self.search([("revolut_leg_key", "=", identity)], limit=1)
            if existing:
                if existing.journal_id != journal or existing.date != values["date"] or (journal.currency_id or journal.company_id.currency_id).compare_amounts(existing.amount, values["amount"]):
                    raise UserError(_("A previously imported Revolut transaction has changed."))
            else:
                self.with_company(journal.company_id).create(dict(values, journal_id=journal.id))

    @api.model
    def _cron_revolut_current(self):
        journals = self.env["account.journal"].search([("revolut_current_feed", "=", True)])
        for journal in journals:
            if not treasury_only(self.env, journal.company_id.id):
                self.with_company(journal.company_id)._sync_current(journal)

    def _sync_current(self, journal):
        account = journal.revolut_account
        currency = (journal.currency_id or journal.company_id.currency_id).name
        settings = self.env["ir.config_parameter"].sudo()
        key = f"revolut_business.current.{journal.id}.{account}.{journal.revolut_first_day}"
        exact = journal._revolut_start()
        if exact:
            key = journal._revolut_cursor_key()
        state = json.loads(settings.get_str(key, "{}"))
        start = exact or datetime.combine(journal.revolut_first_day, time.min)
        # Not named "cursor": Odoo's translation lookup treats a local of that name as a database cursor.
        position = datetime.fromisoformat(state["cursor"]) if state.get("cursor") else start
        now = fields.Datetime.now()
        if start >= now:
            return
        company = journal.company_id.id
        signal = settings.get_str(parameter(company, "signal"))
        if (not exact and feed_mode(self.env, company) == "webhook" and state.get("cursor")
                and signal == state.get("signal") and now - timedelta(hours=6) < position <= now):
            return
        savings = journal.revolut_usage == "savings"
        cfg = configuration(self.env, company, treasury_purpose(self.env, company) if savings else "feed")
        accounts = call(cfg, "GET", "accounts", params={"account_type": "current"}) if not savings else []
        if not savings and not any(a["id"] == account and a["currency"] == currency and a["account_type"] == "current" for a in accounts):
            raise UserError(_("Verify the Revolut current account and journal currency."))
        pending = dict(state.get("pending", {})) if exact else dict.fromkeys(state.get("pending", []))
        # Rotate unfinished IDs so older payments remain observable beyond the listing window.
        for tx_id in list(pending)[:10]:
            if exact:
                # A scoped savings key may only read the account transaction list.
                created = datetime.fromisoformat(pending[tx_id])
                rows = call(cfg, "GET", "transactions", params={"account": account, "count": 1000,
                            "from": (created - timedelta(seconds=1)).isoformat(),
                            "to": (created + timedelta(seconds=1)).isoformat()})
                if not isinstance(rows, list) or len(rows) >= 1000:
                    raise UserError(_("Incomplete pending transaction lookup."))
                tx = next((row for row in rows if row["id"] == tx_id), None)
                if tx is None:
                    pending[tx_id] = pending.pop(tx_id)
                    continue
            else:
                tx = call(cfg, "GET", "transaction/" + str(UUID(tx_id)))
            if tx["id"] != tx_id:
                raise UserError(_("Revolut returned an unexpected transaction."))
            pending.pop(tx_id)
            self._observe_current(journal, tx, account, currency, pending)
        for _window in range(7):
            if position >= now:
                break
            end = min(now, position + timedelta(days=1))
            # Re-read the boundary for delayed visibility. Unique leg IDs absorb overlaps.
            lower = max(start, position - timedelta(minutes=5))
            while True:
                rows = call(cfg, "GET", "transactions", params={
                    "account": account, "from": lower.isoformat() + "Z", "to": end.isoformat() + "Z", "count": 1000})
                if not isinstance(rows, list):
                    raise UserError(_("Invalid Revolut transaction page."))
                if len(rows) < 1000:
                    break
                if lower < position:
                    lower = position
                    continue
                if end - position <= timedelta(seconds=1):
                    raise UserError(_("Too many Revolut transactions in one second. The feed cursor has been retained."))
                end = position + (end - position) / 2
            for tx in rows:
                self._observe_current(journal, tx, account, currency, pending)
            position = end
        settings.set_str(key, json.dumps({"cursor": position.isoformat(), "pending": pending if exact else list(pending), "signal": signal}))

    def _observe_current(self, journal, tx, account, currency, pending):
        if not journal._revolut_eligible(tx):
            return
        tx_id = str(UUID(tx["id"]))
        if tx["state"] in ("created", "pending"):
            pending.setdefault(tx_id, tx.get("created_at"))
            return
        if tx["state"] == "completed":
            self._import_completed(journal, tx, account, currency)
        elif tx["state"] not in ("failed", "declined", "reverted"):
            raise UserError(_("Unknown Revolut transaction state. The feed cursor has been retained."))
        pending.pop(tx_id, None)
