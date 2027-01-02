import json
from datetime import datetime, time, timedelta, timezone
from dateutil.relativedelta import relativedelta
from uuid import UUID

from ..audit import security_event
from ..vault import parameter, treasury_purpose, config_path
from .feed_settings import treasury_only, feed_mode

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class Journal(models.Model):
    _inherit = "account.journal"

    revolut_usage = fields.Selection([("funding", "Current account"), ("savings", "Treasury savings")],
                                     groups="account.group_account_manager", copy=False)
    revolut_current_feed = fields.Boolean(string="Import current-account transactions",
                                          groups="account.group_account_manager", copy=False)
    revolut_account = fields.Char(string="Revolut account ID", groups="account.group_account_manager", copy=False)
    revolut_interest_transaction = fields.Char(
        string="Verified interest transaction ID", groups="account.group_account_manager", copy=False,
        help="Enter the ID of a completed interest credit matched to this savings statement. "
             "The feed takes the account ID from its credit leg.")
    revolut_first_day = fields.Date(string="First day to import", groups="account.group_account_manager", copy=False)
    revolut_beneficiaries = fields.One2many("revolut.beneficiary", "journal_id", groups="account.group_account_manager")
    _unique_account = models.Constraint("UNIQUE(company_id, revolut_account)", "This Revolut account already has a journal.")

    def _revolut_start(self):
        cutover = self.company_id.sudo().revolut_feed_cutover
        if not cutover:
            return None
        return max(cutover, datetime.combine(self.revolut_first_day, time.min))

    def _revolut_eligible(self, transaction):
        start = self._revolut_start()
        if start is None:
            return True
        stamp = datetime.fromisoformat(transaction["created_at"])
        if stamp.tzinfo is None:
            raise ValueError("Revolut creation time has no UTC offset.")
        return stamp.astimezone(timezone.utc).replace(tzinfo=None) >= start

    def _revolut_cursor_key(self):
        return f"revolut_business.timed.{self.id}.{self.revolut_account}.{self._revolut_start().isoformat()}"

    def _revolut_feed_healthy(self):
        self.ensure_one()
        if not (self.revolut_account and self.revolut_first_day):
            return False
        try:
            path = config_path()
            if not path or not path.is_file():
                return False
        except (OSError, UserError):
            return False
        company = self.company_id.id
        treasury = self.revolut_usage == "savings"
        if not treasury and (not self.revolut_current_feed or treasury_only(self.env, company)):
            return False
        kind = "treasury" if treasury else "current"
        cron = self.env.ref("revolut_business.cron_revolut_" + kind).sudo()
        if not cron.active or cron.failure_count or not cron.lastcall:
            return False
        suffix = f"{self.id}.{self.revolut_account}.{self.revolut_first_day}"
        prefix = "next_day" if treasury else "current"
        params = self.env["ir.config_parameter"].sudo()
        exact = self._revolut_start()
        key = self._revolut_cursor_key() if exact else f"revolut_business.{prefix}.{suffix}"
        cursor = params.search([("key", "=", key)], limit=1)
        if not cursor:
            return False
        purpose = treasury_purpose(self.env, company) if treasury else "feed"
        credential = params.search([("key", "=", parameter(company, purpose))], limit=1)
        if credential and credential.write_date > cursor.write_date:
            return False
        now = fields.Datetime.now()
        interval = relativedelta(**{cron.interval_type: cron.interval_number})
        grace = timedelta(minutes=5)
        if now > cron.lastcall + interval + grace:
            return False
        webhook = feed_mode(self.env, company) == "webhook"
        if webhook:
            worker = self.env.ref("revolut_business.cron_revolut_events").sudo()
            failed_events = self.env["revolut.business.event"].sudo().search_count([
                ("company_id", "=", company), ("retrieval_failed", "=", True)], limit=1)
            if not worker.active or worker.failure_count or failed_events:
                return False
        if treasury and not exact:
            # A daily run covers closed UTC days. Require a successful bank read
            # and coverage through the preceding run, including empty days.
            try:
                day = fields.Date.to_date(cursor.value)
            except (TypeError, ValueError):
                return False
            valid_until = max(cursor.write_date + interval, cursor.write_date + timedelta(days=1))
            return bool(day and cron.lastcall.date() <= day <= now.date() and now <= valid_until + grace)
        try:
            stamp = fields.Datetime.to_datetime(json.loads(cursor.value)["cursor"].replace("T", " "))
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
        if not stamp:
            return False
        idle = timedelta(hours=6) if webhook and not exact else timedelta()
        return stamp <= now <= stamp + idle + interval + grace

    def _get_journal_dashboard_data_batched(self):
        dashboard = super()._get_journal_dashboard_data_batched()
        for journal in self:
            data = dashboard[journal.id]
            if journal.type == "bank" and journal.sudo()._revolut_feed_healthy():
                data["revolut_feed_healthy"] = True
                data["display_connect_bank_in_dashboard"] = False
        return dashboard

    @api.constrains("type", "revolut_account", "revolut_first_day", "revolut_usage", "revolut_current_feed", "revolut_interest_transaction")
    def _check_revolut(self):
        for journal in self:
            if journal.revolut_current_feed and journal.revolut_usage != "funding":
                raise ValidationError(_("Select a current account for the current-account feed."))
            if not journal.revolut_usage:
                continue
            try:
                identifiers = [journal.revolut_account]
                if journal.revolut_usage == "savings":
                    identifiers.append(journal.revolut_interest_transaction)
                if (journal.type != "bank" or not any(identifiers)
                        or any(str(UUID(value)) != value for value in identifiers if value)):
                    raise ValueError
            except ValueError:
                raise ValidationError(_("Choose a bank journal and enter a valid Revolut account or savings interest transaction UUID."))
            if (journal.revolut_usage == "savings" or journal.revolut_current_feed) and not journal.revolut_first_day:
                raise ValidationError(_("Choose the first statement day after the last reconciled import."))


class Beneficiary(models.Model):
    _name = "revolut.beneficiary"
    _description = "Revolut beneficiary mapping"
    _check_company_auto = True
    _rec_name = "bank_id"

    journal_id = fields.Many2one("account.journal", required=True, ondelete="cascade", check_company=True)
    company_id = fields.Many2one(related="journal_id.company_id", store=True)
    bank_id = fields.Many2one("res.partner.bank", string="Trusted bank account", required=True, check_company=True)
    counterparty_id = fields.Char(required=True)
    destination_id = fields.Char(string="Revolut beneficiary account ID", required=True)
    verified_number = fields.Char(required=True, readonly=True, copy=False)
    _unique_bank = models.Constraint("UNIQUE(journal_id, bank_id)", "This beneficiary already has a mapping.")

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            bank = self.env["res.partner.bank"].browse(vals["bank_id"])
            if not bank.allow_out_payment:
                raise ValidationError(_("Trust and verify this beneficiary account first."))
            vals["verified_number"] = bank.sanitized_account_number
        records = super().create(vals_list)
        for rec in records:
            security_event("beneficiary_mapped", user=self.env.uid, mapping=rec.id, journal=rec.journal_id.id,
                           bank_account=rec.bank_id.id)
        return records

    def unlink(self):
        for rec in self:
            security_event("beneficiary_removed", user=self.env.uid, mapping=rec.id, journal=rec.journal_id.id,
                           bank_account=rec.bank_id.id)
        return super().unlink()

    def write(self, vals):
        if {"bank_id", "verified_number", "journal_id", "counterparty_id", "destination_id"} & vals.keys():
            raise ValidationError(_("Remove the old mapping and verify a new one to change the beneficiary."))
        return super().write(vals)

    @api.constrains("counterparty_id", "destination_id")
    def _check_ids(self):
        for rec in self:
            try:
                UUID(rec.counterparty_id)
                UUID(rec.destination_id)
            except ValueError:
                raise ValidationError(_("Both Revolut identifiers must be UUIDs."))
