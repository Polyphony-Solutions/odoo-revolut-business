import hmac
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from odoo import _
from odoo.exceptions import UserError


# Odoo.sh mounts the connected project here, including when the addon is a submodule.
PROJECT_ROOT = Path("/home/odoo/src/user")
PROJECT_PROFILE = Path(".config/revolut-business.json")


def config_path():
    """An explicit host profile always wins, including when it is misconfigured."""
    override = os.environ.get("ODOO_REVOLUT_CONFIG")
    if override is not None:
        if not override:
            raise UserError(_("ODOO_REVOLUT_CONFIG is set but empty."))
        return Path(override)
    candidate = PROJECT_ROOT / PROJECT_PROFILE
    if not candidate.resolve().is_relative_to(PROJECT_ROOT.resolve()):
        raise UserError(_("The project Revolut profile must be inside the connected repository."))
    return candidate if candidate.is_file() else None


def host_profile(env, company_id):
    path = config_path()
    if path is None:
        raise UserError(_("Configure a Revolut host profile or add the private project profile."))
    with path.open(encoding="utf-8") as source:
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


def treasury_purpose(env, company_id):
    params = env["ir.config_parameter"].sudo()
    return "treasury" if params.get_str(parameter(company_id, "treasury")) else "feed"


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
