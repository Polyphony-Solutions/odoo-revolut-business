import base64
import json
import time
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.serialization import load_pem_private_key


def signature(key, timestamp, request):
    url = urlsplit(request.url)
    message = (timestamp + request.method + url.path + url.query).encode()
    return base64.b64encode(key.sign(message + (request.body or b""))).decode()


def call(config, method, path, *, params=None, payload=None):
    write_path = {"draft": "payment-drafts", "payment": "pay"}.get(config.get("purpose"))
    if method != "GET" and (method != "POST" or path != write_path):
        raise ValueError("This credential cannot perform the requested operation.")
    if method == "POST" and config["environment"] == "production" and not config.get("signing_pem"):
        raise ValueError("Production payment requests must be signed.")
    host = {"sandbox": "sandbox-b2b.revolut.com", "production": "b2b.revolut.com"}[config["environment"]]
    headers = {"Authorization": "Bearer " + config["api_key"]}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    req = requests.Request(method, f"https://{host}/api/1.0/{path}", headers=headers,
                           params=params, data=body).prepare()
    if config.get("signing_pem"):
        key = load_pem_private_key(config["signing_pem"].encode(), password=None)
        timestamp = str(time.time_ns() // 1000000)
        req.headers["Revolut-Api-Timestamp"] = timestamp
        req.headers["Revolut-Api-Signature"] = signature(key, timestamp, req)
    with requests.Session() as session:
        session.trust_env = False
        response = session.send(req, timeout=(5, 20), allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise ValueError(f"Revolut returned HTTP {response.status_code}")
    return response.json()
