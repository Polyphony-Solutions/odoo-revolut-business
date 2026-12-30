import hmac
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon, AccountTestInvoicingHttpCommon
from ..models import event, integration
from ..models.feed_settings import feed_mode
from ..vault import callback_token, parameter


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



@tagged("post_install", "-at_install")
class TestTreasuryWebhook(AccountTestInvoicingHttpCommon):
    def test_scoped_webhook_and_missed_daily_credit(self):
        journal = self.company_data['default_journal_bank'].sudo()
        yesterday = fields.Datetime.now().date() - timedelta(days=1)
        account = str(uuid4())
        company = journal.company_id
        journal.write({'revolut_account': account, 'revolut_usage': 'savings',
                       'revolut_first_day': yesterday})
        currency = (journal.currency_id or company.currency_id).name
        credits = [
            dict(id=str(uuid4()), type='interest', state='completed',
                 created_at=str(yesterday)+'T08:00:00Z', completed_at=str(yesterday)+'T08:00:01Z',
                 legs=[dict(account_id=account, leg_id=str(uuid4()), currency=currency, amount=amount)])
            for amount in (0.41, 0.42)]
        settings = self.env['ir.config_parameter'].sudo()
        settings.set_str(parameter(company.id, 'mode'), 'webhook')
        settings.set_bool(parameter(company.id, 'treasury_only'), True)
        queue = self.env['revolut.business.event'].sudo()
        lines = self.env['account.bank.statement.line'].sudo().with_company(company)
        def rows():
            return lines.search([('journal_id', '=', journal.id), ('revolut_leg_key', '!=', False)])
        path = f"/revolut/business/events/{company.id}/{callback_token(self.env, company.id)}"
        def notify(transaction, kind):
            body = json.dumps({'event': kind, 'data': {'id': transaction}}).encode()
            stamp = str(time.time_ns() // 1000000)
            sig = hmac.digest(b'fixture', b'v1.' + stamp.encode() + b'.' + body, 'sha256').hex()
            headers = {'Content-Type': 'application/json', 'Revolut-Request-Timestamp': stamp,
                       'Revolut-Signature': 'v1=' + sig}
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 204)
        def scoped_read(cfg, method, path, *, params):
            self.assertEqual((method, path, params['account']), ('GET', 'transactions', account))
            self.assertEqual(params['from'], str(yesterday))
            return credits
        with patch('odoo.addons.revolut_business.webhook.configuration', return_value={'api_key': 'fixture'}), patch.object(
                event, 'configuration', return_value={}), patch.object(
                event, 'call', side_effect=scoped_read) as notifications, patch.object(
                integration, 'configuration', return_value={}), patch.object(
                integration, 'call', side_effect=scoped_read) as recovery, patch.dict(
                os.environ, ODOO_REVOLUT_CONFIG='synthetic'):
            notify(str(uuid4()), 'TransactionCreated')
            queue._cron_retrieve()
            self.assertFalse(rows())
            credits[0]['state'] = 'pending'
            notify(credits[0]['id'], 'TransactionCreated')
            queue._cron_retrieve()
            self.assertFalse(rows())
            credits[0]['state'] = 'completed'
            notify(credits[0]['id'], 'TransactionStateChanged')
            queue._cron_retrieve()
            original = rows()
            self.assertEqual(len(original), 1)
            self.assertEqual(original.amount, 0.41)
            notify(credits[0]['id'], 'TransactionStateChanged')
            queue._cron_retrieve()
            self.assertEqual(rows().ids, original.ids)
            self.assertEqual(notifications.call_count, 3)
            # No notification for the second credit. Run the scheduled recovery action.
            lines._cron_revolut_treasury()
            both = rows()
            self.assertEqual(sorted(both.mapped('amount')), [0.41, 0.42])
            self.assertIn(original, both)
            # Force the same closed day through recovery once more.
            cursor = f'revolut_business.next_day.{journal.id}.{account}.{yesterday}'
            settings.set_str(cursor, str(yesterday))
            lines._cron_revolut_treasury()
            self.assertEqual(rows().ids, both.ids)
            self.assertEqual(recovery.call_count, 2)
