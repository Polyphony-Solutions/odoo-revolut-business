import hmac
import json
import os

from cryptography.fernet import Fernet, InvalidToken
from odoo import _
from odoo.exceptions import UserError


def host_profile(env, company_id):
    path = os.environ.get("ODOO_REVOLUT_CONFIG")
    if not path:
        raise UserError(_("Ask your host administrator to configure the Revolut credential file."))
    with open(path, encoding="utf-8") as source:
        config = json.load(source)
    params = env["ir.config_parameter"].sudo()
    if config["database"] != env.cr.dbname or config["uuid"] != params.get_str("database.uuid"):
        raise UserError(_("The Revolut configuration belongs to another database."))
    profile = config.get("companies", {}).get(str(company_id), {})
    if profile.get("environment") not in ("sandbox", "production"):
        raise UserError(_("Configure this company's environment on the host."))
    if profile["environment"] == "production" and params.get_bool("database.is_neutralized"):
        raise UserError(_("Production credentials cannot be used by a neutralised database."))
    return profile


def cipher(profile):
    if not profile.get("vault_key"):
        raise UserError(_("Ask your host administrator to install a company-specific Fernet vault key."))
    return Fernet(profile["vault_key"])


def decode(profile, ciphertext):
    try:
        return json.loads(cipher(profile).decrypt(ciphertext.encode()))
    except (InvalidToken, ValueError):
        raise UserError(_("This credential could not be opened with the company's vault key.")) from None


def callback_token(env, company_id):
    # Domain separation keeps the routing token independent of the Revolut signing secret.
    secret = env["ir.config_parameter"].sudo().get_str("database.secret")
    if not secret:
        raise UserError(_("The database secret is required for webhook setup."))
    message = f"revolut-business/callback/v1/{env.cr.dbname}/{company_id}".encode()
    return hmac.digest(secret.encode(), message, "sha256").hex()


def parameter(company_id, purpose):
    return f"revolut_business.connection.{company_id}.{purpose}"


def configuration(env, company_id, purpose="feed"):
    profile = host_profile(env, company_id)
    encrypted = env["ir.config_parameter"].sudo().get_str(parameter(company_id, purpose))
    if encrypted:
        data = decode(profile, encrypted)
        if (data["company"], data["environment"], data["purpose"]) != (company_id, profile["environment"], purpose):
            raise UserError(_("This credential does not match the company, environment or operation."))
        return data
    if purpose == "feed" and profile.get("api_key"):
        return profile
    raise UserError(_("Complete Revolut setup for this operation first."))
