"""LiteLLM proxy adapter.

Mapping: each target queue is a LiteLLM ``model_name`` group. A watch leg is
a deployment added with ``POST /model/new`` whose ``model_info.id`` starts
with ``watch-``; removal is ``POST /model/delete`` for that id only, so
deployments you configured yourself are never touched. Queue order is the
order LiteLLM returns from ``GET /model/info`` (LiteLLM load-balances within
a group; use its fallbacks/routing settings for strict ordering).

Config keys: ``litellm_base_url`` (default http://127.0.0.1:4000),
``litellm_api_key_env`` (default LITELLM_API_KEY; a master/admin key is
needed for /model/new and /model/delete). Smoke calls go to
``smoke_base_url``/``smoke_api_key_env`` when set (recommended:
https://openrouter.ai/api with your OpenRouter key, so each candidate is
tested directly before it joins a group); otherwise they go through the
LiteLLM proxy. The allow list and pricing gates
are not applicable to LiteLLM, so key() returns None and pricing() returns
None; the zero-price catalog check in the core still applies.
"""
from __future__ import annotations

import re

from .. import core
from .base import bearer, http_json, make_catalog, make_note, make_send


def make_io(cfg, transport=None):
    base = (cfg.get("litellm_base_url") or "http://127.0.0.1:4000").rstrip("/")
    key_env = cfg.get("litellm_api_key_env", "LITELLM_API_KEY")
    headers = lambda: bearer(key_env)  # noqa: E731

    def deployments():
        st, d, _ = http_json("GET", base + "/model/info", headers=headers(),
                             transport=transport)
        return (d or {}).get("data") or [] if st == 200 else []

    def queues():
        qs = {name: {"id": name, "models": []} for name in core.targets_of(cfg)}
        for dep in deployments():
            name = dep.get("model_name")
            if name not in qs:
                continue
            info = dep.get("model_info") or {}
            params = dep.get("litellm_params") or {}
            qs[name]["models"].append({
                "id": info.get("id") or "",
                "model": params.get("model") or "",
                "providerId": cfg.get("provider", "openrouter"),
            })
        return qs

    def set_models(queue_id, models):
        """Reconcile watch- legs of one group with the desired list.

        Only watch- deployments are created/deleted; the core only ever
        appends or removes watch- legs, so this diff is exact."""
        current = {m["id"]: m for m in queues()[queue_id]["models"]
                   if str(m["id"]).startswith("watch-")}
        desired = {m["id"]: m for m in models if str(m["id"]).startswith("watch-")}
        for leg_id in current.keys() - desired.keys():
            st, _, _ = http_json("POST", base + "/model/delete", {"id": leg_id},
                                 headers(), transport=transport)
            if st not in (200, 201):
                return False
        for leg_id in desired.keys() - current.keys():
            m = desired[leg_id]
            body = {"model_name": queue_id,
                    "litellm_params": {"model": m["model"]},
                    "model_info": {"id": leg_id}}
            st, _, _ = http_json("POST", base + "/model/new", body,
                                 headers(), transport=transport)
            if st not in (200, 201):
                return False
        got = [m["model"] for m in queues()[queue_id]["models"]
               if str(m["id"]).startswith("watch-")]
        want = [m["model"] for m in models if str(m["id"]).startswith("watch-")]
        return sorted(got) == sorted(want)

    return {"catalog": make_catalog(cfg, transport), "queues": queues,
            "key": lambda: None, "allowlist": None,
            "pricing": lambda: None, "set_price": None,
            "set_models": set_models,
            "send": make_send(cfg, cfg.get("smoke_base_url") or base,
                              cfg.get("smoke_api_key_env") or key_env,
                              transport=transport),
            "note": make_note(cfg, transport)}


def watch_leg_id(router_model: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", router_model.lower()).strip("-")[:70]
    return f"watch-{slug}"
