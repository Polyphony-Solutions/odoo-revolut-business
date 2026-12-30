from datetime import datetime
from decimal import Decimal
from uuid import UUID


def statement_values(transaction, account, currency):
    legs = [leg for leg in transaction["legs"] if leg["account_id"] == account]
    if not legs:
        raise ValueError("Revolut returned a transaction without a Treasury leg")
    values = []
    for leg in legs:
        if leg["currency"] != currency or leg.get("fee"):
            raise ValueError("Treasury currency or fees require review")
        amount = Decimal(str(leg["amount"]))
        if not amount.is_finite():
            raise ValueError("Invalid Treasury amount")
        values.append({
            "revolut_leg_key": f"{account}/{UUID(transaction['id'])}/{UUID(leg['leg_id'])}",
            "date": datetime.fromisoformat(transaction["completed_at"]).date(),
            "payment_ref": leg.get("description") or transaction.get("reference") or transaction["type"],
            "amount": float(amount),
        })
    return values
