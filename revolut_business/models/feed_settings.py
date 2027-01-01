import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from ..audit import security_event
from ..vault import PURPOSES, configuration, flag, parameter


def feed_mode(env, company):
    config = env['ir.config_parameter'].sudo()
    default = 'webhook' if config.get_param(parameter(company, 'webhook')) else 'cron'
    return config.get_param(parameter(company, 'mode'), default)


def treasury_only(env, company):
    return flag(env, parameter(company, 'treasury_only'))


class Company(models.Model):
    _inherit = "res.company"

    def _revolut_credentials(self):
        """Saved credentials as (purpose, saved on, expires on). Dates are False when unknown."""
        self.ensure_one()
        params = self.env["ir.config_parameter"].sudo()
        result = []
        for purpose in PURPOSES:
            saved = params.search([("key", "=", parameter(self.id, purpose))], limit=1)
            if saved.value:
                expires = params.get_param(parameter(self.id, purpose + "_expires"))
                result.append((purpose, saved.write_date.date(), fields.Date.to_date(expires or False)))
        return result

    def _revolut_plaintext_key(self):
        """True when the feed still reads an unencrypted API key from the host file."""
        self.ensure_one()
        if self.env["ir.config_parameter"].sudo().get_param(parameter(self.id, "feed")):
            return False
        try:
            return bool(configuration(self.env, self.id).get("api_key"))
        except (UserError, OSError, KeyError, ValueError):
            return False

    @api.model
    def _cron_revolut_key_expiry(self):
        today = fields.Date.today()
        for company in self.sudo().search([]):
            for purpose, _saved, expires in company._revolut_credentials():
                if expires and expires <= today + timedelta(days=30):
                    security_event("key_expiring", level=logging.WARNING, company=company.id, purpose=purpose,
                                   expires=expires.isoformat())
            if company._revolut_plaintext_key():
                security_event("plaintext_host_key", level=logging.WARNING, company=company.id)

    revolut_feed_cutover = fields.Datetime(string="Feed cutover", groups="base.group_system", copy=False)


class FeedSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    revolut_feed_cutover = fields.Datetime(related='company_id.revolut_feed_cutover', readonly=False)

    revolut_mode = fields.Selection([('cron', 'Scheduled polling'), ('webhook', 'Webhook then retrieve')])
    revolut_credentials = fields.Text(string="Saved credentials", compute="_compute_revolut_credentials")
    revolut_treasury_only = fields.Boolean(string="Treasury feeds only")
    revolut_current_next = fields.Datetime(string='Next current-account check')
    revolut_treasury_next = fields.Datetime(string='Next Treasury check')
    revolut_current_interval = fields.Integer(string='Current-account interval')
    revolut_treasury_interval = fields.Integer(string='Treasury interval')
    revolut_current_unit = fields.Selection(selection=lambda self: self.env['ir.cron']._fields['interval_type']._description_selection(self.env))
    revolut_treasury_unit = fields.Selection(selection=lambda self: self.env['ir.cron']._fields['interval_type']._description_selection(self.env))
    revolut_current_active = fields.Boolean(string='Enable current-account schedule')
    revolut_treasury_active = fields.Boolean(string='Enable Treasury schedule')

    @api.depends("company_id")
    def _compute_revolut_credentials(self):
        today = fields.Date.today()
        for record in self:
            lines = []
            for purpose, saved, expires in record.company_id._revolut_credentials():
                if not expires:
                    status = _("no expiry recorded")
                elif expires < today:
                    status = _("EXPIRED %s", expires)
                elif expires <= today + timedelta(days=30):
                    status = _("EXPIRES SOON %s", expires)
                else:
                    status = _("expires %s", expires)
                lines.append(_("%(purpose)s: updated %(saved)s, %(status)s", purpose=purpose, saved=saved, status=status))
            if record.company_id._revolut_plaintext_key():
                lines.append(_("feed: unencrypted key in the host file. Reconnect the feed to encrypt it."))
            record.revolut_credentials = "\n".join(lines) or _("None saved")

    @api.model
    def get_values(self):
        values = super().get_values()
        values['revolut_treasury_only'] = treasury_only(self.env, self.env.company.id)
        values['revolut_mode'] = feed_mode(self.env, self.env.company.id)
        for kind in ('current', 'treasury'):
            cron = self.env.ref('revolut_business.cron_revolut_' + kind)
            prefix = 'revolut_' + kind
            values.update({prefix+'_interval': cron.interval_number, prefix+'_unit': cron.interval_type,
                           prefix+'_active': cron.active, prefix+'_next': cron.nextcall})
        return values

    def set_values(self):
        if not self.env.user.has_group('base.group_system'):
            raise UserError(_('Only a Settings administrator may configure Revolut.'))
        super().set_values()
        params = self.env['ir.config_parameter'].sudo()
        company = self.env.company.id
        before = (feed_mode(self.env, company), treasury_only(self.env, company))
        if self.revolut_mode:
            if self.revolut_mode == 'webhook' and not params.get_param(parameter(company, 'webhook')):
                raise UserError(_('Configure a webhook signing secret before selecting webhook delivery.'))
            params.set_param(parameter(company, 'mode'), self.revolut_mode)
        params.set_param(parameter(company, 'treasury_only'), 'True' if self.revolut_treasury_only else False)
        after = (feed_mode(self.env, company), treasury_only(self.env, company))
        if before != after:
            security_event("feed_settings_changed", user=self.env.uid, company=company,
                           mode=after[0], treasury_only=after[1])
        for kind in ('current', 'treasury'):
            prefix = 'revolut_' + kind
            unit = self[prefix+'_unit']
            if not unit:
                continue
            interval = self[prefix+'_interval']
            if interval < 1:
                raise UserError(_('The feed interval must be at least one.'))
            cron = self.env.ref('revolut_business.cron_revolut_' + kind)
            values = dict(interval_number=interval, interval_type=unit, active=self[prefix+'_active'])
            if self[prefix+'_next']:
                values['nextcall'] = self[prefix+'_next']
            if any(cron[key] != value for key, value in values.items()):
                cron.write(values)
