"""OmniRoute adapter (the router this tool was extracted from).

Uses OmniRoute's HTTP API: GET/PUT /api/combos, GET/PATCH /api/keys
(allow list), GET/PATCH /api/pricing ($0 pricing before any call), and
/v1/chat/completions for smoke calls. Before every mutation the prior
state is backed up (0600) into the state dir, and every write is verified
by reading it back.

Config keys: ``omniroute_base_url`` (default http://127.0.0.1:20128),
``omniroute_api_key_env`` (default OMNIROUTE_API_KEY),
``smoke_base_url``/``smoke_api_key_env`` to send smoke calls through a
different OpenAI-compatible endpoint (e.g. a local proxy in front of the
router), ``smoke_require_provider_header`` (default true: a smoke response
without an ``x-omniroute-provider`` header was not answered by the router
and counts as a failure).
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from .. import core
from .base import bearer, http_json, make_catalog, make_note, make_send


def make_io(cfg, transport=None):
    base = (cfg.get("omniroute_base_url") or "http://127.0.0.1:20128").rstrip("/")
    key_env = cfg.get("omniroute_api_key_env", "OMNIROUTE_API_KEY")
    headers = lambda: bearer(key_env)  # noqa: E731
    backed = set()

    def api(method, path, body=None):
        st, d, _ = http_json(method, base + path, body, headers(), timeout=60,
                             transport=transport)
        return st, d

    def backup(what, data):
        if what in backed:
            return
        p = os.path.join(core.sdir(cfg),
                         f"{what}-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(data, indent=1).encode())
        finally:
            os.close(fd)
        backed.add(what)

    def queues():
        st, d = api("GET", "/api/combos")
        return {c["name"]: c for c in (d or {}).get("combos", [])} if st == 200 else {}

    def _key_record():
        st, d = api("GET", "/api/keys")
        if st != 200:
            return None
        return next((k for k in (d or {}).get("keys", [])
                     if k.get("name") == cfg.get("allow_list_key")), None)

    def key():
        if not cfg.get("allow_list_key"):
            return None
        rec = _key_record()
        if not rec:
            return {}
        # An explicit (even empty) allowedModels list means allowlist mode;
        # never read it as "all models allowed".
        mode = (rec.get("modelAccessMode") or rec.get("model_access_mode")
                or ("allowlist" if "allowedModels" in rec else "all"))
        return {"allowed_models": list(rec.get("allowedModels") or []),
                "model_access_mode": mode}

    def allowlist(router_model):
        """Union only: existing entries are never removed; verified superset."""
        rec = _key_record()
        if not rec or not rec.get("id"):
            return False
        before = list(rec.get("allowedModels") or [])
        backup("allowlist", {"key": cfg.get("allow_list_key"), "allowedModels": before})
        if router_model in before:
            return True
        st, _ = api("PATCH", f"/api/keys/{rec['id']}",
                    {"allowedModels": before + [router_model]})
        if st not in (200, 201):
            return False
        after = list((_key_record() or {}).get("allowedModels") or [])
        return router_model in after and set(before) <= set(after)

    def _pricing_raw():
        st, d = api("GET", "/api/pricing")
        return d if st == 200 and isinstance(d, dict) else None

    def pricing():
        # {} (not None) on failure: None means "no pricing gate" to the core,
        # and a failed pricing read must never let an unpriced model be called.
        return _pricing_raw() or {}

    def set_price(provider, model):
        before = _pricing_raw()
        if before is None:
            return False
        backup("pricing", before)
        zero = {"input": 0, "output": 0, "cached": 0, "reasoning": 0, "cache_creation": 0}
        st, _ = api("PATCH", "/api/pricing", {provider: {model: zero}})
        after = _pricing_raw() or {}
        return st == 200 and model in (after.get(provider) or {})

    def set_models(combo_id, models):
        _, d = api("GET", "/api/combos")
        backup("combos", d)
        st, _ = api("PUT", f"/api/combos/{combo_id}", {"models": models})
        if st not in (200, 201):
            api("PATCH", f"/api/combos/{combo_id}", {"models": models})
        _, d2 = api("GET", "/api/combos")
        got = next((c for c in (d2 or {}).get("combos", [])
                    if c.get("id") == combo_id), None)
        return bool(got) and ([m.get("model") for m in got.get("models", [])]
                              == [m.get("model") for m in models])

    require = cfg.get("smoke_require_provider_header", True)
    send = make_send(cfg, cfg.get("smoke_base_url") or base,
                     cfg.get("smoke_api_key_env") or key_env,
                     transport=transport,
                     require_header="x-omniroute-provider" if require else None)

    return {"catalog": make_catalog(cfg, transport), "queues": queues, "key": key,
            "allowlist": allowlist, "pricing": pricing, "set_price": set_price,
            "set_models": set_models, "send": send, "note": make_note(cfg, transport)}
