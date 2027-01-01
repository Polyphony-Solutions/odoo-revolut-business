import json
from datetime import datetime, timedelta
from itertools import count
from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger
from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from ..models import event, integration
from ..treasury import statement_values
from ..vault import parameter

EVENT_LOGGER = "odoo.addons.revolut_business.models.event"


def transaction(account, currency, *, state="completed", stamp=None, **changes):
    stamp = (stamp or fields.Datetime.now()).isoformat() + "Z"
    leg = {"leg_id": str(uuid4()), "account_id": account, "currency": currency, "amount": 1.25}
    leg.update(changes.pop("leg", {}))
    return dict({"id": str(uuid4()), "state": state, "type": "transfer", "created_at": stamp,
                 "completed_at": stamp, "legs": [leg]}, **changes)


class TestStatementValues(TransactionCase):
    def test_unsupported_transactions_are_refused(self):
        for leg in ({"account_id": "other"}, {"currency": "EUR"}, {"fee": 0.1}, {"amount": "NaN"}, {"amount": "Infinity"}):
            with self.subTest(leg=leg), self.assertRaises(ValueError):
                statement_values(transaction("account", "GBP", leg=leg), "account", "GBP")

    def test_label_falls_back_to_reference_then_type(self):
        def label(**changes):
            return statement_values(transaction("account", "GBP", **changes), "account", "GBP")[0]["payment_ref"]
        self.assertEqual(label(leg={"description": "Invoice 1"}, reference="REF"), "Invoice 1")
        self.assertEqual(label(reference="REF"), "REF")
        self.assertEqual(label(), "transfer")


class FeedCase(AccountTestInvoicingCommon):
    def setUp(self):
        super().setUp()
        self.journal = self.company_data["default_journal_bank"].sudo()
        self.company = self.journal.company_id
        self.currency = (self.journal.currency_id or self.company.currency_id).name
        self.account = str(uuid4())
        self.params = self.env["ir.config_parameter"].sudo()
        self.lines = self.env["account.bank.statement.line"].sudo()
        # A clock that starts at noon and moves one second per reading. Results then do not
        # depend on the time of day or on two runs falling within the same second.
        self.now = fields.Datetime.now().replace(hour=12, minute=0, second=0)
        self.today = self.now.date()
        ticks = count(1)
        self.startPatcher(patch.object(fields.Datetime, "now", side_effect=lambda *args: self.now + timedelta(seconds=next(ticks))))
        self.startPatcher(patch.object(fields.Date, "today", side_effect=lambda *args: self.today))

    def map_journal(self, usage="funding", days=0, **values):
        self.journal.write(dict({"revolut_usage": usage, "revolut_account": self.account,
                                 "revolut_current_feed": usage == "funding",
                                 "revolut_first_day": self.today - timedelta(days=days)}, **values))

    def tx(self, **changes):
        return transaction(self.account, self.currency, **changes)

    def imported(self):
        return self.lines.search([("journal_id", "=", self.journal.id), ("revolut_leg_key", "!=", False)])


@tagged("post_install", "-at_install")
class TestEventRetrieval(FeedCase):
    def setUp(self):
        super().setUp()
        self.map_journal()
        self.params.set_param(parameter(self.company.id, "mode"), "webhook")
        self.queue = self.env["revolut.business.event"].sudo()
        self.queue.search([]).unlink()
        self.startPatcher(patch.object(event, "configuration", return_value={}))
        self.bank = self.startPatcher(patch.object(event, "call"))

    def enqueue(self, tx):
        return self.queue.create({"company_id": self.company.id, "transaction": tx["id"], "next_check": self.now})

    def run_cron(self, now=None):
        with patch.object(fields.Datetime, "now", return_value=now or self.now + timedelta(seconds=1)):
            self.queue._cron_retrieve()

    def assertRetried(self, queued):
        with self.assertLogs(EVENT_LOGGER, "WARNING"):
            self.run_cron()
        self.assertTrue(queued.exists().retrieval_failed)
        self.assertEqual(queued.attempts, 1)
        self.assertFalse(self.imported())

    def test_outage_backs_off_then_recovers(self):
        tx = self.tx()
        queued = self.enqueue(tx)
        now = self.now + timedelta(seconds=1)
        for error, minutes in zip([TimeoutError(), ValueError("Revolut returned HTTP 503")] * 4, [1, 2, 4, 8, 16, 32, 60, 60]):
            self.bank.side_effect = error
            with mute_logger(EVENT_LOGGER):
                self.run_cron(now)
            self.assertTrue(queued.retrieval_failed)
            self.assertEqual(queued.next_check, now.replace(microsecond=0) + timedelta(minutes=minutes))
            # Nothing is attempted before the delay has passed.
            calls = self.bank.call_count
            self.run_cron(now + timedelta(seconds=30))
            self.assertEqual(self.bank.call_count, calls)
            now = queued.next_check
        self.bank.side_effect = None
        self.bank.return_value = tx
        self.run_cron(now)
        self.assertFalse(queued.exists())
        self.assertEqual(self.imported().amount, 1.25)

    def test_unusable_responses_are_retried(self):
        tx = self.tx()
        for response in (dict(tx, id=str(uuid4())), dict(tx, state="mystery"), {}, dict(tx, created_at="not-a-date"),
                         dict(tx, legs=[dict(tx["legs"][0], fee=1)]), dict(tx, legs=[dict(tx["legs"][0], currency="XXX")])):
            with self.subTest(response=response):
                queued = self.enqueue(tx)
                self.bank.return_value = response
                self.assertRetried(queued)
                queued.unlink()

    def test_malformed_response_does_not_stop_the_queue(self):
        good, bad = self.tx(), self.tx()
        for broken in ({"legs": None}, {"created_at": None}, {"legs": [dict(bad["legs"][0], amount="abc")]}):
            with self.subTest(broken=broken):
                failed, healthy = self.enqueue(bad), self.enqueue(good)
                responses = {bad["id"]: dict(bad, **broken), good["id"]: good}
                self.bank.side_effect = lambda cfg, method, path: responses[path.split("/")[1]]
                with self.assertLogs(EVENT_LOGGER, "WARNING"):
                    self.run_cron()
                self.assertTrue(failed.exists().retrieval_failed)
                self.assertFalse(healthy.exists())
                self.assertEqual(len(self.imported()), 1)
                failed.unlink()

    def test_finished_events_leave_the_queue(self):
        for state in ("declined", "failed", "reverted"):
            tx = self.tx(state=state)
            queued = self.enqueue(tx)
            self.bank.return_value = tx
            self.run_cron()
            self.assertFalse(queued.exists())
        self.assertFalse(self.imported())
        self.bank.reset_mock()
        self.params.set_param(parameter(self.company.id, "mode"), "cron")
        queued = self.enqueue(self.tx())
        self.run_cron()
        self.assertFalse(queued.exists())
        self.bank.assert_not_called()

    def test_changed_transaction_keeps_the_original_line(self):
        tx = self.tx()
        self.enqueue(tx)
        self.bank.return_value = tx
        self.run_cron()
        line = self.imported()
        queued = self.enqueue(tx)
        self.bank.return_value = dict(tx, legs=[dict(tx["legs"][0], amount=9)])
        with self.assertLogs(EVENT_LOGGER, "WARNING"):
            self.run_cron()
        self.assertTrue(queued.retrieval_failed)
        self.assertEqual(self.imported(), line)
        self.assertEqual(line.amount, 1.25)

    def test_scoped_lookup_errors(self):
        self.map_journal("savings")
        self.params.set_param(parameter(self.company.id, "treasury_only"), "True")
        tx = self.tx()
        for response in ([tx] * 1000, {"error": "x"}, [dict(tx, state="mystery")]):
            queued = self.enqueue(tx)
            self.bank.return_value = response
            self.assertRetried(queued)
            queued.unlink()
        for state in ("declined", "failed", "reverted"):
            queued = self.enqueue(tx)
            self.bank.return_value = [dict(tx, state=state)]
            self.run_cron()
            self.assertFalse(queued.exists())
        self.assertFalse(self.imported())

    def test_large_queue_continues_in_another_run(self):
        for _index in range(51):
            self.enqueue(self.tx())
        self.bank.side_effect = lambda cfg, method, path: self.tx(id=path.split("/")[1], state="failed")
        with patch.object(type(self.env["ir.cron"]), "_trigger") as trigger:
            self.run_cron()
            self.assertEqual(self.queue.search_count([]), 1)
            trigger.assert_called_once()
            self.run_cron()
            self.assertFalse(self.queue.search_count([]))
            trigger.assert_called_once()

    def test_old_receipts_are_removed(self):
        receipts = self.env["revolut.webhook.receipt"].sudo()
        old, recent = receipts.create([
            {"company_id": self.company.id, "digest": name, "received": self.now - timedelta(days=days)}
            for name, days in (("old", 3), ("recent", 1))])
        receipts.flush_model()
        receipts._gc_old_deliveries()
        receipts.invalidate_model()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())


@tagged("post_install", "-at_install")
class TestPollingErrors(FeedCase):
    def setUp(self):
        super().setUp()
        self.rows = []
        self.details = {}
        self.accounts = [{"id": self.account, "currency": self.currency, "account_type": "current"}]
        self.startPatcher(patch.object(integration, "configuration", return_value={}))
        self.startPatcher(patch.object(integration, "config_path", return_value="fixture"))
        self.bank = self.startPatcher(patch.object(integration, "call", side_effect=self.respond))

    def respond(self, config, method, path, params=None):
        self.assertEqual(method, "GET")
        if path == "accounts":
            return self.accounts
        if path == "transactions":
            return self.rows(params) if callable(self.rows) else self.rows
        return self.details[path.split("/")[1]]

    def cursor_key(self):
        return f"revolut_business.current.{self.journal.id}.{self.account}.{self.journal.revolut_first_day}"

    def state(self):
        return json.loads(self.params.get_param(self.cursor_key(), "{}"))

    def assertHeld(self, error=UserError):
        """The run stops and the cursor stays put, so the next run reads the same period again."""
        before = self.state()
        with self.assertRaises(error):
            self.lines._cron_revolut_current()
        self.assertEqual(self.state(), before)

    def test_wrong_account_or_currency_stops_the_feed(self):
        self.map_journal()
        good, = self.accounts
        for accounts in ([], [dict(good, currency="XXX")], [dict(good, id=str(uuid4()))], [dict(good, account_type="savings")]):
            self.accounts = accounts
            self.assertHeld()
        self.assertFalse(self.imported())

    def test_outage_then_recovery_imports_once(self):
        self.map_journal(days=1)
        tx = self.tx(stamp=self.now - timedelta(hours=1))
        for error in (TimeoutError(), ValueError("Revolut returned HTTP 503")):
            self.bank.side_effect = error
            self.assertHeld(type(error))
        self.bank.side_effect = self.respond
        self.rows = [tx]
        self.lines._cron_revolut_current()
        self.assertEqual(len(self.imported()), 1)
        self.assertTrue(self.state()["cursor"])

    def test_bad_rows_hold_the_cursor(self):
        self.map_journal()
        for rows, error in (({"error": "x"}, UserError), ([self.tx(state="mystery")], UserError),
                            ([self.tx(leg={"fee": 1})], ValueError), ([self.tx(leg={"currency": "XXX"})], ValueError)):
            with self.subTest(rows=rows):
                self.rows = rows
                self.assertHeld(error)
        self.assertFalse(self.imported())

    def test_failed_transactions_are_skipped(self):
        self.map_journal(days=1)
        self.rows = [self.tx(state=state) for state in ("failed", "declined", "reverted")]
        self.lines._cron_revolut_current()
        self.assertFalse(self.imported())
        self.assertFalse(self.state()["pending"])

    def test_full_pages_are_split_without_losing_rows(self):
        self.map_journal(days=2)
        first = datetime.combine(self.journal.revolut_first_day, datetime.min.time())
        txs = [self.tx(stamp=first + timedelta(hours=hours)) for hours in (1, 7, 13, 19, 25, 31)]

        def page(params):
            lower, upper = (datetime.fromisoformat(params[key]).replace(tzinfo=None) for key in ("from", "to"))
            if upper - lower > timedelta(hours=7):
                return [None] * 1000
            return [tx for tx in txs if lower <= datetime.fromisoformat(tx["created_at"]).replace(tzinfo=None) < upper]

        self.rows = page
        # Each run reads a limited number of windows, so a busy account catches up over several runs.
        for _run in range(4):
            self.lines._cron_revolut_current()
        self.assertEqual(len(self.imported()), len(txs))

    def test_full_second_holds_the_cursor(self):
        self.map_journal(days=1)
        self.rows = [None] * 1000
        self.assertHeld()
        self.assertFalse(self.imported())

    def test_changed_transaction_is_reported(self):
        self.map_journal(days=1)
        tx = self.tx()
        self.rows = [tx]
        self.lines._cron_revolut_current()
        line = self.imported()
        self.params.set_param(self.cursor_key(), "{}")
        self.rows = [dict(tx, legs=[dict(tx["legs"][0], amount=9)])]
        self.assertHeld()
        self.assertEqual(self.imported(), line)
        self.assertEqual(line.amount, 1.25)

    def test_pending_lookup_must_return_the_same_transaction(self):
        self.map_journal(days=1)
        tx = self.tx(state="pending")
        self.rows = [tx]
        self.lines._cron_revolut_current()
        self.assertEqual(self.state()["pending"], [tx["id"]])
        self.rows = []
        self.details[tx["id"]] = self.tx()
        self.assertHeld()
        self.details[tx["id"]] = dict(tx, state="completed")
        self.lines._cron_revolut_current()
        self.assertFalse(self.state()["pending"])
        self.assertEqual(len(self.imported()), 1)

    def test_future_start_reads_nothing(self):
        self.map_journal(days=-2)
        self.lines._cron_revolut_current()
        self.bank.assert_not_called()

    def test_timed_cutover_pending_lookup(self):
        self.company.sudo().revolut_feed_cutover = self.now - timedelta(days=1)
        self.map_journal(days=1)
        key = self.journal._revolut_cursor_key()
        tx = self.tx(state="pending", stamp=self.now - timedelta(hours=2))
        self.rows = [tx]
        self.lines._cron_revolut_current()
        def pending():
            return json.loads(self.params.get_param(key))["pending"]
        self.assertEqual(list(pending()), [tx["id"]])
        # A lookup that does not return it yet keeps it pending.
        self.rows = []
        self.lines._cron_revolut_current()
        self.assertEqual(list(pending()), [tx["id"]])
        for rows in ([tx] * 1000, {"error": "x"}):
            self.rows = rows
            with self.assertRaises(UserError):
                self.lines._cron_revolut_current()
            self.assertEqual(list(pending()), [tx["id"]])
        self.rows = [dict(tx, state="completed")]
        self.lines._cron_revolut_current()
        self.assertFalse(pending())
        self.assertEqual(len(self.imported()), 1)
        # A creation time without an offset cannot be compared with the cutover.
        self.rows = [dict(self.tx(), created_at=self.now.isoformat())]
        with self.assertRaises(ValueError):
            self.lines._cron_revolut_current()

    def treasury_day(self):
        key = f"revolut_business.next_day.{self.journal.id}.{self.account}.{self.journal.revolut_first_day}"
        return self.params.get_param(key)

    def test_treasury_holds_an_incomplete_day(self):
        self.map_journal("savings", days=2)
        self.params.set_param(parameter(self.company.id, "treasury"), "separate")
        for rows in ([None] * 1000, {"error": "x"}):
            self.rows = rows
            with self.assertRaises(UserError):
                self.lines._cron_revolut_treasury()
            self.assertFalse(self.treasury_day())
        tx = self.tx(stamp=self.now - timedelta(days=2))
        for state in ("pending", "created"):
            self.rows = [dict(tx, state=state)]
            self.lines._cron_revolut_treasury()
            self.assertFalse(self.treasury_day())
        self.assertFalse(self.imported())
        self.rows = [dict(tx, state="declined")]
        self.lines._cron_revolut_treasury()
        self.assertEqual(self.treasury_day(), str(self.today))
        self.assertFalse(self.imported())

    def test_treasury_needs_a_host_profile(self):
        self.map_journal("savings", days=2)
        with patch.object(integration, "config_path", return_value=None):
            self.lines._cron_revolut_treasury()
        self.bank.assert_not_called()

    def test_treasury_account_must_be_verified(self):
        interest = self.tx(type="interest")
        reference = interest["id"]
        self.map_journal("savings", days=2, revolut_interest_transaction=reference)
        leg, = interest["legs"]
        for changes in ({"id": str(uuid4())}, {"state": "pending"}, {"type": "transfer"}, {"legs": []},
                        {"legs": [leg, leg]}, {"legs": [dict(leg, amount=-1)]}, {"legs": [dict(leg, currency="XXX")]},
                        {"legs": [dict(leg, account_id=str(uuid4()))]}):
            with self.subTest(changes=changes):
                self.details[reference] = dict(interest, **changes)
                with self.assertRaises(UserError):
                    self.lines._cron_revolut_treasury()
        self.journal.revolut_interest_transaction = False
        self.accounts = []
        with self.assertRaises(UserError):
            self.lines._cron_revolut_treasury()
        self.accounts = [{"id": self.account, "currency": self.currency}]
        self.lines._cron_revolut_treasury()
        self.assertEqual(self.treasury_day(), str(self.today))

    def test_failed_event_marks_the_feed_unhealthy(self):
        self.map_journal()
        self.env.ref("revolut_business.cron_revolut_current").sudo().write({"active": True, "lastcall": self.now})
        self.params.set_param(parameter(self.company.id, "mode"), "webhook")
        self.params.set_param(self.cursor_key(), json.dumps({"cursor": self.now.isoformat()}))
        queued = self.env["revolut.business.event"].sudo().create(
            {"company_id": self.company.id, "transaction": str(uuid4()), "retrieval_failed": True})
        with patch("odoo.addons.revolut_business.models.setup.config_path") as path:
            path.return_value.is_file.return_value = True
            self.assertFalse(self.journal._revolut_feed_healthy())
            queued.unlink()
            self.assertTrue(self.journal._revolut_feed_healthy())
            for value in ("not json", "{}", '{"cursor": null}'):
                self.params.set_param(self.cursor_key(), value)
                self.assertFalse(self.journal._revolut_feed_healthy())
