import hashlib
import hmac
import json
import logging
import re
import time
from threading import Lock
from uuid import UUID

from odoo import http
from odoo.exceptions import UserError
from odoo.http import request

from .audit import security_event
from .vault import callback_token, configuration, parameter
from .models.feed_settings import feed_mode


class CallbackBudget:
    """Per-process burst allowance, isolated by database and verified company URL."""
    def __init__(self, rate=10, burst=100):
        self.rate = rate
        self.burst = burst
        self.buckets = {}
        self.lock = Lock()
        self.last_prune = 0

    def admit(self, key):
        with self.lock:
            now = time.monotonic()
            refill_time = self.burst / self.rate
            if now - self.last_prune >= max(60, refill_time):
                self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < refill_time}
                self.last_prune = now
            tokens, previous = self.buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - previous) * self.rate)
            if tokens < 1:
                return False
            self.buckets[key] = (tokens - 1, now)
            return True


_callback_budget = CallbackBudget()
# Keeps a flood of bad requests from flooding the log as well.
_log_budget = CallbackBudget(rate=1, burst=20)


def _log_rejection(reason, company, status):
    if _log_budget.admit((request.env.cr.dbname, reason)):
        security_event("webhook_rejected", level=logging.WARNING, reason=reason, company=company,
                       status=status, source=request.httprequest.remote_addr)


def _valid_headers(timestamp, signatures, now):
    return (re.fullmatch(r"[0-9]{13}", timestamp) is not None
            and abs(now - int(timestamp)) <= 300_000
            and 0 < len(signatures) <= 1024
            and any(re.fullmatch(r"v1=[0-9a-f]{64}", item.strip()) for item in signatures.split(",")))


def verified_signal(body, timestamp, signatures, secret, now):
    if not _valid_headers(timestamp, signatures, now):
        return None
    digest = hmac.digest(secret.encode(), b"v1." + timestamp.encode() + b"." + body, "sha256").hex()
    expected = ("v1=" + digest).encode()
    if not any(hmac.compare_digest(expected, value.strip().encode()) for value in signatures.split(",")):
        return None
    try:
        event = json.loads(body)
        if event["event"] in ("TransactionCreated", "TransactionStateChanged"):
            UUID(event["data"]["id"])
            return hashlib.sha256(body).hexdigest()
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


class RevolutWebhook(http.Controller):
    @http.route(["/revolut/business/events/<int:company>",
                 "/revolut/business/events/<int:company>/<string:token>"], type="http", auth="public",
                methods=["POST"], csrf=False, save_session=False, max_content_length=262144)
    def receive(self, company, token=None):
        def reply(status, reason=None):
            if reason:
                _log_rejection(reason, company, status)
            return request.make_response("", status=status)
        req = request.httprequest
        stamp = req.headers.get("Revolut-Request-Timestamp", "")
        signatures = req.headers.get("Revolut-Signature", "")
        now = time.time() * 1000
        if not _valid_headers(stamp, signatures, now):
            return reply(403, "stale_or_malformed_headers")
        if company < 1 or company > 2147483647:
            return reply(404, "unknown_company")
        params = request.env["ir.config_parameter"].sudo()
        if token is not None:
            if not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                    callback_token(request.env, company), token):
                return reply(404, "wrong_callback_token")
        else:
            # Only already-configured, pre-upgrade subscriptions use the original URL.
            if not request.env["res.company"].sudo().browse(company).exists():
                return reply(404, "unknown_company")
            if params.get_param(parameter(company, "private_callback")):
                return reply(404, "retired_callback_url")
        if feed_mode(request.env, company) != "webhook":
            return reply(404, "webhook_mode_off")
        if req.mimetype != "application/json":
            return reply(415, "content_type")
        # The original URL is guessable, so each sender has its own allowance there.
        sender = None if token is not None else req.remote_addr
        if not _callback_budget.admit((request.env.cr.dbname, company, sender)):
            _log_rejection("rate_limited", company, 429)
            return request.make_response("", headers=[("Retry-After", "1")], status=429)
        try:
            cfg = configuration(request.env, company, "webhook")
        except (UserError, OSError, KeyError, ValueError):
            return reply(403, "signing_secret_unavailable")
        signal = verified_signal(req.get_data(), stamp, signatures, cfg["api_key"], now)
        if not signal:
            return reply(403, "invalid_signature_or_event")
        if not request.env["revolut.webhook.receipt"].sudo()._claim(company, signal):
            return reply(204)
        transaction = json.loads(req.get_data())["data"]["id"]
        request.env["revolut.business.event"].sudo()._enqueue(company, transaction)
        params.set_param(parameter(company, "signal"), signal)
        return reply(204)
