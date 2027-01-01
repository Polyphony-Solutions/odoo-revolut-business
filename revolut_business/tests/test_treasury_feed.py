import os
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from odoo import fields
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .. import vault
from ..models import integration


@tagged("post_install", "-at_install")
class TestTreasuryFeed(AccountTestInvoicingCommon):
    def test_interest_credits_repeat(self):
        account = str(uuid4())
        rows = []
        for days, amount in [(2, 0.31), (1, 0.32)]:
            stamp = (fields.Date.today() - timedelta(days=days)).isoformat() + "T08:00:00Z"
            rows.append({"id": str(uuid4()), "state": "completed", "type": "interest",
                         "created_at": stamp, "completed_at": stamp,
                         "legs": [{"account_id": account, "leg_id": str(uuid4()),
                                   "amount": amount, "currency": "GBP"}]})
        self._verify_two_imports(rows)

    def _verify_two_imports(self, rows):
        journal = self.company_data["default_journal_bank"].sudo()
        currency = self.env.ref("base.GBP")
        currency.sudo().active = True
        first = date.fromisoformat(min(tx["created_at"][:10] for tx in rows))
        anchor = rows[0]
        account = anchor["legs"][0]["account_id"]
        journal.write({"currency_id": currency.id, "revolut_usage": "savings",
                       "revolut_interest_transaction": anchor["id"], "revolut_first_day": first})
        lines = self.env["account.bank.statement.line"].sudo()

        def read(cfg, method, path, **kwargs):
            self.assertEqual(method, "GET")
            if path == "transaction/" + anchor["id"]:
                return anchor
            self.assertEqual(path, "transactions")
            params = kwargs["params"]
            self.assertEqual(params["account"], account)
            return [tx for tx in rows if params["from"] <= tx["created_at"][:10] < params["to"]]

        with TemporaryDirectory() as tmp, patch.dict(os.environ), patch.object(
                vault, "PROJECT_ROOT", Path(tmp)), patch.object(
                integration, "configuration", return_value={}), patch.object(integration, "call", side_effect=read):
            os.environ.pop("ODOO_REVOLUT_CONFIG", None)
            profile = Path(tmp) / vault.PROJECT_PROFILE
            profile.parent.mkdir()
            profile.write_text("{}")
            lines._cron_revolut_treasury()
            self.assertEqual(journal.revolut_account, account)
            domain = [("journal_id", "=", journal.id), ("revolut_leg_key", "!=", False)]
            imported = lines.search(domain)
            self.assertEqual(len(imported), 2)
            expected = {(tx["completed_at"][:10], tx["legs"][0]["amount"],
                         f"{account}/{tx['id']}/{tx['legs'][0]['leg_id']}") for tx in rows}
            self.assertEqual({(str(line.date), line.amount, line.revolut_leg_key) for line in imported}, expected)
            self.assertEqual(imported.currency_id, currency)
            key = f"revolut_business.next_day.{journal.id}.{account}.{first}"
            self.env["ir.config_parameter"].sudo().set_param(key, first.isoformat())
            lines._cron_revolut_treasury()
            self.assertEqual(lines.search(domain).ids, imported.ids)
