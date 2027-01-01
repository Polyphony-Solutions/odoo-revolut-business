import hmac
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from odoo import _
from odoo.exceptions import UserError
from odoo.tools import str2bool


# Odoo.sh mounts the connected project here, including when the addon is a submodule.
PROJECT_ROOT = Path("/home/odoo/src/user")
PROJECT_PROFILE = Path(".config/revolut-business.json")
# Everyone who can read the repository or a staging build can read a project profile.
PROJECT_PRODUCTION_OPT_IN = "revolut_business.allow_production_project_profile"
PURPOSES = ("feed", "treasury", "draft", "payment", "webhook")


def flag(env, key):
    """Odoo 19 stores system parameters as text, so "False" must not count as true."""
    return str2bool(env["ir.config_parameter"].sudo().get_param(key, "False"), False)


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
    if config["database"] != env.cr.dbname or config["uuid"] != params.get_param("database.uuid"):
        raise UserError(_("The Revolut configuration belongs to another database."))
    profile = config.get("companies", {}).get(str(company_id), {})
    if profile.get("environment") not in ("sandbox", "production"):
        raise UserError(_("Configure this company's environment on the host."))
    if profile["environment"] == "production" and params.get_param("database.is_neutralized"):
        raise UserError(_("Production credentials cannot be used by a neutralised database."))
    if (profile["environment"] == "production" and os.environ.get("ODOO_REVOLUT_CONFIG") is None
            and not flag(env, PROJECT_PRODUCTION_OPT_IN)):
        raise UserError(_("The project profile is stored in Git and cannot hold production keys. "
                          "Use ODOO_REVOLUT_CONFIG, or see the README to accept this risk."))
    return profile


def cipher(profile):
    if not profile.get("vault_key"):
        raise UserError(_("Ask your host administrator to install a company-specific Fernet vault key."))
    keys = [profile["vault_key"]]
    if profile.get("vault_key_previous"):
        keys.append(profile["vault_key_previous"])
    # New values use the first key. The previous key only opens existing values during a rotation.
    return MultiFernet([Fernet(key) for key in keys])


def decode(profile, ciphertext):
    try:
        return json.loads(cipher(profile).decrypt(ciphertext.encode()))
    except (InvalidToken, ValueError):
        raise UserError(_("This credential could not be opened with the company's vault key.")) from None


def callback_token(env, company_id):
    # Domain separation keeps the routing token independent of the Revolut signing secret.
    secret = env["ir.config_parameter"].sudo().get_param("database.secret")
    if not secret:
        raise UserError(_("The database secret is required for webhook setup."))
    message = f"revolut-business/callback/v1/{env.cr.dbname}/{company_id}".encode()
    return hmac.digest(secret.encode(), message, "sha256").hex()


def parameter(company_id, purpose):
    return f"revolut_business.connection.{company_id}.{purpose}"


def store(env, company_id, purpose, sealed, expires=None):
    """Save or clear a credential together with its recorded expiry date."""
    params = env["ir.config_parameter"].sudo()
    params.set_param(parameter(company_id, purpose), sealed)
    params.set_param(parameter(company_id, purpose + "_expires"), expires.isoformat() if sealed and expires else False)


def rotate(env, company_id):
    """Re-encrypt every saved credential with the current vault key."""
    profile = host_profile(env, company_id)
    params = env["ir.config_parameter"].sudo()
    done = []
    for purpose in PURPOSES:
        sealed = params.get_param(parameter(company_id, purpose))
        if sealed:
            decode(profile, sealed)
            params.set_param(parameter(company_id, purpose), cipher(profile).rotate(sealed.encode()).decode())
            done.append(purpose)
    return done


def require_signing(config):
    if config["environment"] == "production" and not config.get("signing_pem"):
        raise UserError(_("Production payment and draft keys must be signed. "
                          "Add a signing key in Revolut, then save the API key and its signing private key again."))


def treasury_purpose(env, company_id):
    params = env["ir.config_parameter"].sudo()
    return "treasury" if params.get_param(parameter(company_id, "treasury")) else "feed"


def configuration(env, company_id, purpose="feed"):
    profile = host_profile(env, company_id)
    encrypted = env["ir.config_parameter"].sudo().get_param(parameter(company_id, purpose))
    if encrypted:
        data = decode(profile, encrypted)
        if (data["company"], data["environment"], data["purpose"]) != (company_id, profile["environment"], purpose):
            raise UserError(_("This credential does not match the company, environment or operation."))
        return data
    if purpose == "feed" and profile.get("api_key"):
        return profile
    raise UserError(_("Complete Revolut setup for this operation first."))
