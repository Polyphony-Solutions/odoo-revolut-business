from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from ..models import event
from ..models.feed_settings import feed_mode
from ..vault import parameter


@tagged("post_install", "-at_install")
class TestDeliveryModes(AccountTestInvoicingCommon):
    def test_settings_round_trip(self):
        env = self.env
        settings = env['res.config.settings'].sudo()
        p = env['ir.config_parameter'].sudo()
        company = env.company.id
        values = settings.get_values()
        self.assertEqual(values['revolut_mode'], 'cron')
        self.assertEqual(values['revolut_current_interval'], 15)
        rec = settings.create({'revolut_mode':'webhook', 'revolut_current_interval':7,
                               'revolut_current_unit':'minutes', 'revolut_current_active':True})
        with self.assertRaises(UserError), env.cr.savepoint():
            rec.set_values()
        p.set_str(parameter(company,'webhook'),'synthetic-secret-placeholder')
        rec.set_values()
        after = settings.get_values()
        self.assertEqual((after['revolut_mode'], after['revolut_current_interval']), ('webhook', 7))
        rec.revolut_mode = 'cron'
        rec.set_values()
        self.assertEqual(feed_mode(env, company), 'cron')
        self.assertIn('revolut_mode', str(settings.get_view(view_type='form')['arch']))

    def test_event_pending_completed_and_replayed(self):
        journal = self.company_data['default_journal_bank'].sudo()
        company = journal.company_id.id
        account, txid = str(uuid4()), str(uuid4())
        today = fields.Date.today()
        journal.write({'revolut_account':account,'revolut_usage':'savings','revolut_first_day':today})
        currency = (journal.currency_id or journal.company_id.currency_id).name
        tx = dict(id=txid, state='pending', type='interest',created_at=str(today)+'T08:00:00Z',
                  legs=[dict(account_id=account,leg_id=str(uuid4()),currency=currency,amount=0.88)])
        events = self.env['revolut.business.event'].sudo()
        lines = self.env['account.bank.statement.line']
        domain = [('journal_id','=',journal.id),('revolut_leg_key','!=',False)]
        self.env['ir.config_parameter'].sudo().set_str(parameter(company,'mode'),'webhook')
        with patch.object(event,'configuration',return_value={}), patch.object(event,'call',return_value=tx) as bank:
            events._enqueue(company,txid)
            events._enqueue(company,txid)
            self.assertEqual(events.search_count([('transaction','=',txid)]),1)
            events._cron_retrieve()
            self.assertFalse(lines.search(domain))
            tx.update(state='completed',completed_at=tx['created_at'])
            events._enqueue(company,txid)
            events._cron_retrieve()
            first = lines.search(domain)
            self.assertEqual(len(first),1)
            events._enqueue(company,txid)
            events._cron_retrieve()
            self.assertEqual(lines.search(domain).ids,first.ids)
            bank.assert_called_with({},'GET','transaction/'+txid)
