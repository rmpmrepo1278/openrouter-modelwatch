"""JSON adapter: the router state lives in a JSON file you control.

Useful on its own (the file is a ready-made fallback list for any tool that
reads JSON) and as a staging step: run modelwatch against the file, review
the diff, then sync it into your real router however you like.

File shape (created empty if missing)::

    {"queues": {"free-fallback": {"id": "free-fallback", "models": [...]},
                "hard": {...}},
     "allowed_models": ["openrouter/..."],   // optional allow list
     "pricing": {"openrouter": {"<model id>": {"input": 0, "output": 0}}}}

Config keys: ``json_path`` (default ``<state_dir>/router.json``),
``smoke_base_url`` + ``smoke_api_key_env`` for the smoke calls (any
OpenAI-compatible endpoint, e.g. https://openrouter.ai/api). Without a
smoke endpoint, candidates are reported but never added.
"""
from __future__ import annotations

import json
import os

from .. import core
from .base import make_catalog, make_note, make_send


def make_io(cfg, transport=None):
    path = os.path.expanduser(cfg.get("json_path")
                              or os.path.join(core.sdir(cfg), "router.json"))

    def load():
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save(data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)

    def queues():
        data = load()
        qs = data.get("queues") or {}
        for name in core.targets_of(cfg):
            qs.setdefault(name, {"id": name, "models": []})
        return qs

    def key():
        if not cfg.get("allow_list_key"):
            return None
        return {"allowed_models": list(load().get("allowed_models") or []),
                "model_access_mode": "allowlist"}

    def allowlist(router_model):
        data = load()
        cur = list(data.get("allowed_models") or [])
        if router_model not in cur:
            data["allowed_models"] = cur + [router_model]  # union only
            save(data)
        return router_model in (load().get("allowed_models") or [])

    def pricing():
        return load().get("pricing") or {}

    def set_price(provider, model):
        data = load()
        data.setdefault("pricing", {}).setdefault(provider, {})[model] = {
            "input": 0, "output": 0, "cached": 0, "reasoning": 0, "cache_creation": 0}
        save(data)
        return model in ((load().get("pricing") or {}).get(provider) or {})

    def set_models(queue_id, models):
        data = load()
        data.setdefault("queues", {})[queue_id] = {"id": queue_id, "models": models}
        save(data)
        got = (load().get("queues") or {}).get(queue_id) or {}
        return [m.get("model") for m in got.get("models", [])] == [m.get("model") for m in models]

    base = cfg.get("smoke_base_url")
    send = (make_send(cfg, base, cfg.get("smoke_api_key_env", "OPENROUTER_API_KEY"),
                      transport=transport)
            if base else (lambda model, prompt: (0, "no smoke endpoint configured", None)))

    return {"catalog": make_catalog(cfg, transport), "queues": queues, "key": key,
            "allowlist": allowlist, "pricing": pricing, "set_price": set_price,
            "set_models": set_models, "send": send, "note": make_note(cfg, transport)}
