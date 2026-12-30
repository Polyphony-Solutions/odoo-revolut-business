import logging
from datetime import datetime, timedelta
from uuid import UUID

from odoo import api, fields, models
from odoo.exceptions import UserError
from requests import RequestException

from ..client import call
from ..vault import configuration
from .feed_settings import feed_mode

_logger = logging.getLogger(__name__)


class RevolutEvent(models.Model):
    _name = 'revolut.business.event'
    _description = 'Revolut transaction retrieval'
    _order = 'next_check, id'

    company_id = fields.Many2one('res.company', required=True, ondelete='cascade')
    transaction = fields.Char(required=True)
    next_check = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    attempts = fields.Integer(default=0)
    _transaction_unique = models.Constraint('UNIQUE(company_id, transaction)', 'Transaction already queued.')

    @api.model
    def _enqueue(self, company, transaction):
        # Provider retries and state changes share a single unit of work.
        self.flush_model(['next_check', 'attempts'])
        self.env.cr.execute("""
            INSERT INTO revolut_business_event (company_id, transaction, next_check, attempts)
            VALUES (%s, %s, %s, 0)
            ON CONFLICT (company_id, transaction) DO UPDATE
            SET next_check = EXCLUDED.next_check
        """, [company, str(UUID(transaction)), fields.Datetime.now()])
        self.invalidate_model(['next_check'], flush=False)
        self.env.ref('revolut_business.cron_revolut_events').sudo()._trigger(coalesce=1)

    def _retrieve(self):
        company = self.company_id
        if feed_mode(self.env, company.id) != 'webhook':
            return True
        journals = self.env['account.journal'].search([
            ('company_id', '=', company.id), ('revolut_account', '!=', False),
            '|', ('revolut_current_feed', '=', True), ('revolut_usage', '=', 'savings')])
        if not journals:
            return True
        tx = call(configuration(self.env, company.id), 'GET', 'transaction/' + self.transaction)
        if tx.get('id') != self.transaction:
            raise ValueError('Unexpected Revolut transaction ID')
        state = tx['state']
        if state in ('created', 'pending'):
            return False
        if state in ('declined', 'failed', 'reverted'):
            return True
        if state != 'completed':
            raise ValueError('Unknown Revolut transaction state')
        accounts = {leg['account_id'] for leg in tx['legs']}
        created = datetime.fromisoformat(tx['created_at']).date()
        for journal in journals.filtered(lambda j: j.revolut_account in accounts):
            if journal.revolut_first_day and created >= journal.revolut_first_day:
                currency = (journal.currency_id or company.currency_id).name
                self.env['account.bank.statement.line'].with_company(company)._import_completed(
                    journal, tx, journal.revolut_account, currency)
        return True

    @api.model
    def _cron_retrieve(self):
        now = fields.Datetime.now()
        events = self.sudo().search([('next_check', '<=', now)], limit=51)
        for event in events[:50]:
            try:
                with self.env.cr.savepoint():
                    done = event._retrieve()
            except (ValueError, KeyError, RequestException, OSError, UserError):
                _logger.warning('Revolut retrieval needs retry for queue record %s', event.id)
                done = False
            if done:
                event.unlink()
            else:
                minutes = min(60, 2 ** min(6, event.attempts))
                when = now + timedelta(minutes=minutes)
                event.write({'attempts': event.attempts + 1, 'next_check': when})
        if len(events) > 50:
            self.env.ref('revolut_business.cron_revolut_events').sudo()._trigger(coalesce=1)


class WebhookReceipt(models.Model):
    _name = 'revolut.webhook.receipt'
    _description = 'Verified Revolut webhook delivery'
    _log_access = False

    company_id = fields.Many2one('res.company', required=True, ondelete='cascade')
    digest = fields.Char(required=True)
    received = fields.Datetime(required=True, index=True)
    _delivery_unique = models.Constraint('UNIQUE(company_id, digest)', 'Delivery already received.')

    @api.model
    def _claim(self, company, digest):
        # Claim and enqueue share the request transaction. A failed enqueue releases the claim.
        self.env.cr.execute("""
            INSERT INTO revolut_webhook_receipt (company_id, digest, received)
            VALUES (%s, %s, %s) ON CONFLICT (company_id, digest) DO NOTHING RETURNING id
        """, [company, digest, fields.Datetime.now()])
        return bool(self.env.cr.fetchone())

    @api.autovacuum
    def _gc_old_deliveries(self):
        self.env.cr.execute("DELETE FROM revolut_webhook_receipt WHERE received < %s",
                            [fields.Datetime.now() - timedelta(days=2)])
