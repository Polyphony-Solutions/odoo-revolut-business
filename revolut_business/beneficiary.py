"""Compare a trusted Odoo bank account with the Revolut account that will receive the money."""
import re


def _clean(value):
    return re.sub(r"[\W_]+", "", value or "").upper()


def _from_gb_iban(number):
    """A GB IBAN contains the sort code and account number."""
    if re.fullmatch(r"GB\d{2}[A-Z]{4}\d{14}", number):
        return {("local", number[8:14], number[14:])}
    return set()


def _bic(value):
    """Keep a specific branch identifier; an omitted branch denotes XXX."""
    value = _clean(value)
    if re.fullmatch(r"[A-Z0-9]{4}[A-Z]{2}[A-Z0-9]{2}", value):
        return value + "XXX"
    if re.fullmatch(r"[A-Z0-9]{4}[A-Z]{2}[A-Z0-9]{5}", value):
        return value
    return ""


def odoo_identities(number, clearing, bic):
    number, clearing, bic = _clean(number), _clean(clearing), _bic(bic)
    if not number:
        return set()
    result = {("number", number)} | _from_gb_iban(number)
    if clearing:
        result.add(("local", clearing, number))
    if bic:
        result.add(("bic", bic, number))
    return result


def provider_identities(account):
    result = set()
    for field in ("iban", "clabe"):
        number = _clean(account.get(field))
        if number:
            result |= {("number", number)} | _from_gb_iban(number)
    number = _clean(account.get("account_no"))
    if number:
        # Domestic account numbers are only unique within a bank or branch.
        codes = {_clean(account.get(field)) for field in ("sort_code", "routing_number", "bsb_code", "ifsc")} - {""}
        result |= {("local", code, number) for code in codes}
        if not codes and (bic := _bic(account.get("bic"))):
            result.add(("bic", bic, number))
    return result


def matches(counterparty, counterparty_id, destination_id, currency, *, number, clearing, bic):
    """True only if the mapped destination is active and holds the same bank account."""
    if counterparty.get("id") != counterparty_id or counterparty.get("state") != "created":
        return False
    accounts = [a for a in counterparty.get("accounts") or [] if a.get("id") == destination_id]
    if len(accounts) != 1 or accounts[0].get("currency") != currency:
        return False
    return bool(odoo_identities(number, clearing, bic) & provider_identities(accounts[0]))
