import json

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..audit import security_event
from ..client import call
from ..vault import (
    callback_token, cipher, configuration, decode, host_profile, parameter, require_signing, rotate, store,
    treasury_purpose,
)


class Connect(models.TransientModel):
    _name = "revolut.connect"
    _description = "Revolut Business setup"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    purpose = fields.Selection([("feed", "Connect read-only feeds"), ("map", "Map another bank journal"),
                                ("treasury", "Connect separate Treasury feed"), ("draft", "Enable payment drafts"), ("payment", "Enable direct outgoing payments"),
                                ("disable", "Disable outgoing payments"), ("webhook", "Enable webhook delivery"),
                                ("poll", "Return to scheduled polling"),
                                ("rotate", "Re-encrypt saved credentials")], required=True, default="feed")
    webhook_url = fields.Char(compute="_compute_url")
    credential = fields.Char(store=False)
    expires = fields.Date(string="Key expiry date")

    @api.depends("company_id")
    def _compute_url(self):
        for record in self:
            company = record.company_id.id
            record.webhook_url = (f"{record.get_base_url()}/revolut/business/events/{company}/"
                                  f"{callback_token(record.env, company)}") if company else False

    signing_key = fields.Text(store=False)
    sealed = fields.Text(readonly=True, groups="base.group_system")

    def _seal(self, vals, existing=None):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only a Settings administrator can configure Revolut."))
        if "sealed" in vals or any(k.startswith("default_") and k[8:] in ("sealed", "credential", "signing_key")
                                   for k in self.env.context):
            raise AccessError(_("Credential defaults are reserved."))
        company = vals.get("company_id", existing.company_id.id if existing else self.env.company.id)
        if company != self.env.company.id:
            raise AccessError(_("Switch to the company you want to configure."))
        key = vals.pop("credential", None)
        signing = vals.pop("signing_key", None)
        if key:
            purpose = vals.get("purpose", existing.purpose if existing else "feed")
            profile = host_profile(self.env, company)
            data = {"company": company, "environment": profile["environment"], "purpose": purpose,
                    "api_key": key.strip(), "signing_pem": signing or ""}
            vals["sealed"] = cipher(profile).encrypt(json.dumps(data).encode()).decode()
        elif signing:
            raise UserError(_("Enter the API key together with its signing key."))
        elif "purpose" in vals or "company_id" in vals:
            vals["sealed"] = False

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._seal(vals)
        return super().create(vals_list)

    def write(self, vals):
        self.ensure_one()
        self._seal(vals, self)
        return super().write(vals)

    def _mapping_action(self, accounts):
        mapping = self.env["revolut.map.journal"].create({})
        self.env["revolut.account.choice"].create([
            {"mapping_id": mapping.id, "account_id": a["id"],
             "name": f"{a.get('name') or a['id']} ({a.get('currency', '')})"}
            for a in accounts if a.get("account_type") == "current"])
        return {"type": "ir.actions.act_window", "name": _("Map a Revolut journal"),
                "res_model": mapping._name, "res_id": mapping.id, "view_mode": "form", "target": "new"}

    def action_connect(self):
        self.ensure_one()
        self.check_access("write")
        company = self.env.company.id
        if self.company_id.id != company or not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Open setup as a Settings administrator in the selected company."))
        params = self.env["ir.config_parameter"].sudo()
        purpose = self.purpose
        if purpose == "map":
            accounts = call(configuration(self.env, company), "GET", "accounts")
            action = self._mapping_action(accounts)
            self.unlink()
            return action
        if purpose == "rotate":
            security_event("credentials_reencrypted", user=self.env.uid, company=company,
                           purposes=",".join(rotate(self.env, company)))
            self.unlink()
            return {"type": "ir.actions.act_window_close"}
        if purpose == "disable":
            store(self.env, company, "draft", False)
        if purpose in ("disable", "poll"):
            store(self.env, company, "payment" if purpose == "disable" else "webhook", False)
        else:
            profile = host_profile(self.env, company)
            if not self.sealed:
                raise UserError(_("Enter a credential before continuing."))
            data = decode(profile, self.sealed)
            if (data["company"], data["environment"], data["purpose"]) != (company, profile["environment"], purpose):
                raise UserError(_("Re-enter the credential for this operation."))
            if purpose in ("payment", "draft"):
                require_signing(data)
            if purpose == "treasury":
                journals = self.env["account.journal"].sudo().search([
                    ("company_id", "=", company), ("revolut_usage", "=", "savings")])
                if not journals or any(not j.revolut_account for j in journals):
                    raise UserError(_("Map the verified Treasury account on its bank journal first."))
                for journal in journals:
                    rows = call(data, "GET", "transactions", params={"account": journal.revolut_account, "count": 1})
                    if not isinstance(rows, list) or any(not any(
                            leg.get("account_id") == journal.revolut_account for leg in tx["legs"]) for tx in rows):
                        raise UserError(_("Revolut did not return the mapped Treasury account."))
            if purpose in ("feed", "payment", "draft"):
                try:
                    accounts = call(data, "GET", "accounts")
                    if purpose != "feed":
                        # Each payment compares its beneficiary with Revolut before submission.
                        call(data, "GET", "counterparties", params={"limit": 1})
                    if purpose == "draft":
                        funding = self.env["account.journal"].sudo().search([
                            ("company_id", "=", company), ("revolut_usage", "=", "funding")])
                        if not {a["id"] for a in accounts}.intersection(funding.mapped("revolut_account")):
                            raise UserError(_("Map the funding journal to an account visible to the draft key first."))
                        if data["api_key"] == configuration(self.env, company)["api_key"]:
                            raise UserError(_("Use a dedicated draft key."))
                    elif purpose == "payment":
                        feed_config = configuration(self.env, company)
                        if data["api_key"] == feed_config["api_key"]:
                            raise UserError(_("Create a separate payment credential in Revolut."))
                        feed = call(feed_config, "GET", "accounts")
                        if not {a["id"] for a in accounts}.intersection(a["id"] for a in feed):
                            raise UserError(_("The payment key must see an account on this company's feed."))
                    else:
                        call(data, "GET", "transactions", params={"count": 1})
                except (OSError, ValueError, KeyError, TypeError):
                    raise UserError(_("Revolut could not verify read access. Check the environment, key and permissions.")) from None
            if purpose == "feed":
                for previous in ("payment", "draft", "webhook"):
                    store(self.env, company, previous, False)
            if purpose in ("payment", "draft"):
                store(self.env, company, "draft" if purpose == "payment" else "payment", False)
            store(self.env, company, purpose, self.sealed, self.expires)
        if purpose == "webhook":
            params.set_param(parameter(company, "private_callback"), "1")
        if purpose in ("feed", "poll"):
            self.env["revolut.business.event"].sudo().search([("company_id", "=", company)]).unlink()
        if purpose in ("feed", "poll", "webhook"):
            params.set_param(parameter(company, "mode"), "webhook" if purpose == "webhook" else "cron")
        security_event("connection_changed", user=self.env.uid, company=company, purpose=purpose)
        result = self._mapping_action(accounts) if purpose == "feed" else {"type": "ir.actions.act_window_close"}
        self.unlink()
        return result


class JournalMapping(models.TransientModel):
    _name = "revolut.map.journal"
    _description = "Map a Revolut bank journal"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    journal_id = fields.Many2one("account.journal", string="Bank journal")
    usage = fields.Selection([("funding", "Current account"), ("savings", "Treasury savings")],
                             required=True, default="funding")
    choice_id = fields.Many2one("revolut.account.choice", string="Revolut current account", ondelete="set null")
    interest_tx = fields.Char(string="Verified interest transaction ID")
    first_day = fields.Date(string="First uncovered UTC day")
    enable_schedule = fields.Boolean(string="Activate the shared schedule for all mapped journals")

    def action_map(self):
        self.ensure_one()
        self.check_access("write")
        journal = self.journal_id
        if (not self.env.user.has_group("base.group_system") or self.company_id != self.env.company
                or journal.company_id != self.env.company or journal.type != "bank"):
            raise AccessError(_("Select a bank journal in the current company."))
        journal.check_access("write")
        if journal.revolut_usage:
            raise UserError(_("Review this existing mapping on the journal's Revolut tab."))
        if self.usage == "funding" and self.choice_id.mapping_id != self:
            raise UserError(_("Choose a current account from this connection."))
        purpose = treasury_purpose(self.env, journal.company_id.id) if self.usage == "savings" else "feed"
        cfg = configuration(self.env, journal.company_id.id, purpose)
        currency = (journal.currency_id or journal.company_id.currency_id).name
        if self.usage == "funding":
            accounts = call(cfg, "GET", "accounts", params={"account_type": "current"})
            if not any(a["id"] == self.choice_id.account_id and a["currency"] == currency
                       and a["account_type"] == "current" for a in accounts):
                raise UserError(_("Select a Revolut current account in the journal currency."))
        journal.write({"revolut_usage": self.usage, "revolut_current_feed": self.usage == "funding",
                       "revolut_account": self.choice_id.account_id if self.usage == "funding" else False,
                       "revolut_interest_transaction": self.interest_tx if self.usage == "savings" else False,
                       "revolut_first_day": self.first_day})
        if self.usage == "savings":
            self.env["account.bank.statement.line"]._treasury_account(journal, cfg, currency)
        if self.enable_schedule:
            suffix = "current" if self.usage == "funding" else "treasury"
            self.env.ref(f"revolut_business.cron_revolut_{suffix}").active = True
        return {"type": "ir.actions.act_window", "res_model": "account.journal",
                "res_id": journal.id, "view_mode": "form"}


class AccountChoice(models.TransientModel):
    _name = "revolut.account.choice"
    _description = "Revolut current account choice"

    mapping_id = fields.Many2one("revolut.map.journal", required=True, ondelete="cascade")
    name = fields.Char(required=True)
    account_id = fields.Char(required=True)
