"""Shared adapter plumbing: catalog fetch, OpenAI-compatible smoke sender,
optional webhook notification. Secrets come from environment variables only;
nothing here logs or returns a credential."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request


def http_json(method, url, body=None, headers=None, timeout=30, transport=None):
    """-> (status, parsed_json_or_None, response_headers_dict).

    ``transport`` is injectable for tests: transport(method, url, body, headers)
    -> (status, obj, headers)."""
    if transport is not None:
        return transport(method, url, body, headers or {})
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw) if raw.strip() else None
        except ValueError:
            obj = None
        return e.code, obj, dict(e.headers or {})


def bearer(env_name):
    tok = os.environ.get(env_name or "", "")
    return {"Authorization": "Bearer " + tok} if tok else {}


def make_catalog(cfg, transport=None):
    def catalog():
        try:
            st, d, _ = http_json("GET", cfg["catalog_url"], timeout=30, transport=transport)
            return (d or {}).get("data") or [] if st == 200 else []
        except Exception:  # noqa: BLE001 - unavailable catalog = no-op run
            return []
    return catalog


def make_send(cfg, base_url, api_key_env, transport=None, extra_headers=None,
              require_header=None):
    """Smoke sender against an OpenAI-compatible /v1/chat/completions."""
    url = base_url.rstrip("/") + "/v1/chat/completions"

    def send(model, prompt):
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "stream": False, "max_tokens": int(cfg["smoke"].get("max_tokens", 400))}
        headers = {**bearer(api_key_env), **(extra_headers or {})}
        t = time.time()
        try:
            st, j, resp_headers = http_json(
                "POST", url, body, headers,
                timeout=float(cfg["smoke"].get("timeout_s", 60)), transport=transport)
        except Exception:  # noqa: BLE001
            return 0, "", round(time.time() - t, 2)
        if require_header and not any(k.lower() == require_header.lower()
                                      for k in (resp_headers or {})):
            st = 0  # not answered by the expected router (e.g. a local fallback did)
        msg = (((j or {}).get("choices") or [{}])[0].get("message") or {})
        return st, msg.get("content") or "", round(time.time() - t, 2)
    return send


def webhook_payload(fmt, text, chat_id=None):
    """Alert presets. fmt: slack|discord|telegram|ntfy|generic.
    Returns (body_dict_or_None, extra_headers). ntfy takes plain text,
    signalled by body None and the text in the Title header path."""
    msg = "Model watch: " + text
    fmt = (fmt or "generic").lower()
    if fmt == "discord":
        return {"content": msg[:2000]}, {}
    if fmt == "telegram":
        return {"chat_id": chat_id or "", "text": msg}, {}
    if fmt == "ntfy":
        return None, {"Title": "Model watch", "X-Message": msg}
    return {"text": msg}, {}  # slack + generic


def make_note(cfg, transport=None):
    """Optional webhook to URL in env var cfg['webhook_url_env'].
    cfg['webhook_format']: slack (default), discord, telegram
    (chat id from env cfg['telegram_chat_id_env']), ntfy, generic.
    Unset URL = silent. Failures never fail a run."""
    url = os.environ.get(cfg.get("webhook_url_env") or "", "")
    if not url:
        return None
    fmt = cfg.get("webhook_format") or "slack"
    chat_id = os.environ.get(cfg.get("telegram_chat_id_env") or "", "")

    def note(text):
        try:
            body, headers = webhook_payload(fmt, text, chat_id)
            if body is None:  # ntfy plain-text POST
                if transport is not None:
                    st, _, _ = transport("POST", url, {"text": text}, headers)
                else:
                    req = urllib.request.Request(
                        url, data=("Model watch: " + text).encode(),
                        method="POST", headers=headers)
                    with urllib.request.urlopen(req, timeout=15) as r:
                        st = r.status
            else:
                st, _, _ = http_json("POST", url, body, headers,
                                     timeout=15, transport=transport)
            return f"webhook:{st}"
        except Exception as e:  # noqa: BLE001
            return "webhook:error:" + type(e).__name__
    return note
