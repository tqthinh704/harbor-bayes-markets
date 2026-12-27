"""Standard-library HTTP and receipt helpers for predicted.gg."""

import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_URL = os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or (
    "https://api.predicted.gg"
)
USER_AGENT = "HarborBayesDesk/1.0"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_json(base_url, api_key, path, payload=None, method=None, timeout=15):
    base = urlsplit(base_url)
    if (base.scheme not in ("http", "https") or not base.hostname or
            base.username is not None or base.query or base.fragment):
        raise ValueError("invalid API base URL")
    if api_key and base.scheme != "https":
        raise ValueError("authenticated requests require HTTPS")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("API path must be relative to the configured origin")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
    request = Request(base_url.rstrip("/") + path, body, headers, method=method)
    with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def describe_http_error(exc):
    # Response bodies and URLs may echo sensitive request data.
    if isinstance(exc, HTTPError):
        code = exc.code
        label = "redirect refused" if 300 <= code < 400 else (
            "request rejected" if 400 <= code < 500 else "server error"
        )
        return f"HTTP {code} ({label})"
    if isinstance(exc, URLError):
        return f"network error ({type(exc.reason).__name__})"
    return type(exc).__name__


def required_env(*names):
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise ValueError(f"set one of {', '.join(names)}")


def unwrap_order_accepted(doc):
    if not isinstance(doc, dict):
        raise ValueError("invalid order response")
    accepted = doc.get("order_accepted")
    if isinstance(accepted, dict):
        return accepted
    if accepted is True or doc.get("type") == "order_accepted":
        return doc.get("data", doc)
    if isinstance(doc.get("order"), dict):
        return doc
    if doc.get("order_id") or doc.get("id"):
        return doc
    raise ValueError("unrecognized order acceptance response")


def write_json_atomic(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(obj, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def compute_bind_nonce(slug, account_id, agent_id):
    message = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(message.encode("utf-8")).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii").lower()[:40]
