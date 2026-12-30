from odoo import _, api, fields, models
from odoo.exceptions import UserError
from ..vault import parameter


def feed_mode(env, company):
    config = env['ir.config_parameter'].sudo()
    default = 'webhook' if config.get_str(parameter(company, 'webhook')) else 'cron'
    return config.get_str(parameter(company, 'mode'), default)


class FeedSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    revolut_mode = fields.Selection([('cron', 'Scheduled polling'), ('webhook', 'Webhook then retrieve')])
    revolut_current_interval = fields.Integer(string='Current-account interval')
    revolut_treasury_interval = fields.Integer(string='Treasury interval')
    revolut_current_unit = fields.Selection(selection=lambda self: self.env['ir.cron']._fields['interval_type']._description_selection(self.env))
    revolut_treasury_unit = fields.Selection(selection=lambda self: self.env['ir.cron']._fields['interval_type']._description_selection(self.env))
    revolut_current_active = fields.Boolean(string='Enable current-account schedule')
    revolut_treasury_active = fields.Boolean(string='Enable Treasury schedule')

    @api.model
    def get_values(self):
        values = super().get_values()
        values['revolut_mode'] = feed_mode(self.env, self.env.company.id)
        for kind in ('current', 'treasury'):
            cron = self.env.ref('revolut_business.cron_revolut_' + kind)
            prefix = 'revolut_' + kind
            values.update({prefix+'_interval': cron.interval_number, prefix+'_unit': cron.interval_type,
                           prefix+'_active': cron.active})
        return values

    def set_values(self):
        if not self.env.user.has_group('base.group_system'):
            raise UserError(_('Only a Settings administrator may configure Revolut.'))
        super().set_values()
        params = self.env['ir.config_parameter'].sudo()
        company = self.env.company.id
        if self.revolut_mode:
            if self.revolut_mode == 'webhook' and not params.get_str(parameter(company, 'webhook')):
                raise UserError(_('Configure a webhook signing secret before selecting webhook delivery.'))
            params.set_str(parameter(company, 'mode'), self.revolut_mode)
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
            if any(cron[key] != value for key, value in values.items()):
                cron.write(values)
