"""Security log lines. Callers pass identifiers only, never keys, tokens or bank details."""
import logging

_logger = logging.getLogger(__name__)


def security_event(event, *, level=logging.INFO, **details):
    fields = " ".join(f"{key}={value!r}" for key, value in sorted(details.items()))
    _logger.log(level, "revolut_security event=%s %s", event, fields)
