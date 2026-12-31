from uuid import UUID

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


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
        return super().create(vals_list)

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
