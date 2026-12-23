"""Router-agnostic core: discover new free / stealth OpenRouter models,
smoke-test them, and append the passing ones to the end of a fallback queue.

Safety invariants (do not weaken):
  * Only zero-priced models are ever considered. Every price the catalog
    lists must be 0; a missing or unparsable price is NOT free.
  * A candidate is priced $0 in the router BEFORE any smoke call, so an
    unpriced model can never trip a key's usage limit.
  * Auto-allowlisting (opt-in) re-verifies the zero price at allowlist
    time, is capped per run, and only ever adds entries.
  * Only models this tool added (``watch-`` legs) are ever removed.
  * Existing queue order is never changed; new legs go after the last
    cloud leg, before any trailing local legs.

The core is pure decision logic plus state/ledger files. All network and
router I/O is supplied by an adapter (see ``modelwatch.adapters``) through
the ``io`` dict documented on :func:`run`.
"""
from __future__ import annotations

import json
import os
import re
import statistics
from datetime import datetime

DEFAULTS = {
    "enabled": True,
    "catalog_url": "https://openrouter.ai/api/v1/models",
    # Target queues ("combos") in your router. Passes are appended to the
    # primary target always, and to the strong target only for strong
    # reasoning models. Set strong_target to null to disable it.
    "primary_target": "free-fallback",
    "strong_target": "hard",
    # Name of the router API key whose model allow list gates candidates.
    # Set to null if your router has no allow list.
    "allow_list_key": None,
    "auto_allowlist": False,       # opt-in: add zero-priced candidates to the allow list
    "max_allowlist_per_run": 6,
    "provider": "openrouter",      # router-side provider prefix, e.g. openrouter/<model id>
    "min_context": 32768,
    "max_added_per_target": 6,     # cap on watch-added legs per target queue
    "remove_after_fail_days": 3,
    "smoke": {"min_pass": 2, "max_median_s": 30, "timeout_s": 60, "max_tokens": 400},
    "strong": {"min_params_b": 100, "min_context": 0},  # 0 = context alone never makes a model "strong"
    "require_tools": True,         # catalog must list tools support
    "min_params_b": 8,             # when the id names a size (e.g. 2.6b), smaller models are skipped
    "skip": ["openrouter/auto", "openrouter/free"],
    "state_dir": ".modelwatch",    # watched.json, ledger.jsonl, last_run.json
    "adapter": "json",
    "webhook_url_env": "MODELWATCH_WEBHOOK_URL",  # optional notifications; unset = silent
    "webhook_format": "slack",  # slack|discord|telegram|ntfy|generic
    "telegram_chat_id_env": "MODELWATCH_TELEGRAM_CHAT_ID",
}

SMOKE = [
    ("Reply with exactly the word: READY", re.compile(r"\bready\b", re.I)),
    ("What is 17 + 25? Answer with the number only.", re.compile(r"\b42\b")),
    ("Name the capital of France in one word.", re.compile(r"\bparis\b", re.I)),
    # Planner-shaped smoke: small prompts pass legs that fail real agent turns
    # (long context, structured output). Require a numbered plan + verdict.
    ("Plan in exactly 3 numbered steps: audit 38 scheduled jobs for silent failures, "
     "verify from actual records not memory, end with the top fix. Then one line starting with Verdict:",
     re.compile(r"1\..*2\..*3\..*verdict", re.I | re.S)),
]
STEALTH_RX = re.compile(r"\b(stealth|cloaked)\b", re.I)


def _deep(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = _deep(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return out


def _truthy(v):
    return v in (True, "on", "true", "yes", 1)


def load_cfg(path=None):
    """Load YAML (if PyYAML is installed) or JSON config, merged over DEFAULTS."""
    raw = {}
    if path:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if path.endswith(".json"):
            raw = json.loads(text) or {}
        else:
            try:
                import yaml
            except ImportError as e:
                raise RuntimeError(
                    "YAML config needs PyYAML (pip install 'openrouter-modelwatch[yaml]'), "
                    "or use a .json config") from e
            raw = yaml.safe_load(text) or {}
    cfg = _deep(DEFAULTS, raw)
    cfg["enabled"] = _truthy(cfg.get("enabled"))
    cfg["auto_allowlist"] = _truthy(cfg.get("auto_allowlist"))
    return cfg


def targets_of(cfg):
    return [t for t in (cfg.get("primary_target"), cfg.get("strong_target")) if t]


def sdir(cfg):
    d = os.path.expanduser(cfg.get("state_dir") or ".modelwatch")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- catalog
def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def is_free(m: dict) -> bool:
    """Every price OpenRouter lists is 0 (a missing or unparsable price is NOT free)."""
    p = m.get("pricing")
    if not isinstance(p, dict) or "prompt" not in p or "completion" not in p:
        return False
    for k, v in p.items():
        if k in ("discount",):
            continue
        f = _f(v)
        if f is None or f != 0:
            if k in ("prompt", "completion", "request"):
                return False
            if f is not None and f > 0 and k in ("image", "web_search", "internal_reasoning",
                                                  "input_cache_read", "input_cache_write", "audio"):
                return False
    return True


def is_stealth(m: dict) -> bool:
    mid = (m.get("id") or "").lower()
    if mid.startswith("openrouter/") and mid not in ("openrouter/auto", "openrouter/free"):
        return True
    return bool(STEALTH_RX.search(m.get("name") or "")
                or STEALTH_RX.search((m.get("description") or "")[:600]))


def text_model(m: dict) -> bool:
    a = m.get("architecture") or {}
    ins, outs = a.get("input_modalities"), a.get("output_modalities")
    if isinstance(ins, list) and "text" not in ins:
        return False
    if isinstance(outs, list) and "text" not in outs:
        return False
    return True


def params_b(mid: str):
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)b(?![a-z])", (mid or "").lower())]
    return max(nums) if nums else None


def is_strong(m: dict, cfg: dict) -> bool:
    sp = m.get("supported_parameters") or []
    if "reasoning" not in sp and "include_reasoning" not in sp:
        return False
    st = cfg.get("strong") or {}
    pb = params_b(m.get("id") or "")
    mc = int(st.get("min_context") or 0)
    return bool(is_stealth(m)
                or (pb and pb >= float(st.get("min_params_b", 100)))
                or (mc and int(m.get("context_length") or 0) >= mc))


def router_id(cfg, or_id: str) -> str:
    return f"{cfg.get('provider', 'openrouter')}/{or_id}"


def queue_models(queue: dict) -> list:
    return [x.get("model") for x in (queue or {}).get("models") or [] if isinstance(x, dict)]


def find_candidates(catalog: list, queues: dict, cfg: dict, watched: dict) -> list:
    """Zero-priced, ``:free`` or stealth/cloaked, text in/out, context and
    tools per config, >= min_params_b when the id names a size, not already
    queued or watched. Stealth first, then newest."""
    inq = set()
    for name in targets_of(cfg):
        inq |= set(queue_models(queues.get(name) or {}))
    out = []
    for m in catalog or []:
        mid = m.get("id") or ""
        if not mid or mid in (cfg.get("skip") or []) or router_id(cfg, mid) in inq or mid in watched:
            continue
        if not is_free(m):
            continue                                     # never a paid model
        stealth = is_stealth(m)
        if not (mid.endswith(":free") or stealth):
            continue
        if not text_model(m) or int(m.get("context_length") or 0) < int(cfg.get("min_context", 0)):
            continue
        if cfg.get("require_tools", True) and "tools" not in (m.get("supported_parameters") or []):
            continue
        pb = params_b(mid)
        if pb is not None and pb < float(cfg.get("min_params_b", 0) or 0):
            continue
        out.append({"id": mid, "router_model": router_id(cfg, mid), "stealth": stealth,
                    "strong": is_strong(m, cfg), "context": int(m.get("context_length") or 0),
                    "created": m.get("created") or 0})
    out.sort(key=lambda c: (not c["stealth"], -int(c["created"] or 0)))
    return out


def allowed(cand_router_model: str, key) -> bool:
    """key=None means the router has no allow list: everything is allowed."""
    if key is None:
        return True
    if not key:
        return False
    if (key.get("model_access_mode") or "all") == "all" and not key.get("allowed_models"):
        return True
    return cand_router_model in (key.get("allowed_models") or [])


# ---------------------------------------------------------------- queues
def is_local_leg(item: dict) -> bool:
    pid = (item.get("providerId") or "").lower()
    return "local" in pid or (item.get("model") or "").lower().startswith("openai-compatible-chat-local")


def append_to_queue(queue: dict, router_model: str, provider: str = "openrouter") -> dict:
    """New models list: the model after the last cloud leg (before trailing
    local legs); nothing else moves."""
    models = list(queue.get("models") or [])
    if router_model in queue_models(queue):
        return {"models": models, "changed": False}
    i = len(models)
    while i > 0 and is_local_leg(models[i - 1]):
        i -= 1
    slug = re.sub(r"[^a-z0-9]+", "-", router_model.lower()).strip("-")[:70]
    item = {"id": f"watch-{slug}", "kind": "model", "model": router_model,
            "providerId": provider, "weight": 0}
    return {"models": models[:i] + [item] + models[i:], "changed": True, "position": i}


def remove_from_queue(queue: dict, router_model: str) -> dict:
    """Only legs this tool added (``watch-`` id) are ever removed."""
    models = list(queue.get("models") or [])
    keep = [x for x in models
            if not (x.get("model") == router_model and str(x.get("id", "")).startswith("watch-"))]
    return {"models": keep, "changed": len(keep) != len(models)}


def watch_count(queue: dict) -> int:
    return sum(1 for x in (queue or {}).get("models") or []
               if str(x.get("id", "")).startswith("watch-"))


# ---------------------------------------------------------------- smoke
def judge(results: list, cfg: dict) -> dict:
    """results: [{"ok": bool, "s": seconds, "status": int}] -> verdict."""
    sm = cfg.get("smoke") or {}
    good = [r for r in results if r.get("ok")]
    lat = [r["s"] for r in results if r.get("s") is not None and r.get("status") == 200]
    med = round(statistics.median(lat), 2) if lat else None
    passed = (len(good) >= int(sm.get("min_pass", 2))
              and med is not None and med <= float(sm.get("max_median_s", 30)))
    return {"pass": passed, "ok": len(good), "of": len(results), "median_s": med}


def smoke(router_model: str, send, cfg: dict) -> dict:
    """send(model, prompt) -> (status, text, seconds). Three short prompts."""
    res = []
    for prompt, rx in SMOKE:
        try:
            st, text, s = send(router_model, prompt)
        except Exception as e:  # noqa: BLE001 - a failed call is a failed prompt
            st, text, s = 0, "error " + type(e).__name__, None
        res.append({"status": st, "ok": st == 200 and bool(rx.search(text or "")), "s": s})
    v = judge(res, cfg)
    v["results"] = [{"status": r["status"], "ok": r["ok"], "s": r["s"]} for r in res]
    return v


def reliability(w: dict) -> dict:
    """Score a watched model from its smoke history.
    history: [{date, pass, median_s}] capped at 30 in state.
    score 0-100: pass rate weighted 70, latency 30 (30s median = 0)."""
    hist = (w or {}).get("history") or []
    if not hist:
        return {"checks": 0, "pass_rate": None, "median_s": None, "score": None}
    passes = sum(1 for h in hist if h.get("pass"))
    rate = passes / len(hist)
    lats = [h["median_s"] for h in hist if h.get("median_s") is not None]
    med = round(statistics.median(lats), 2) if lats else None
    lat_score = max(0.0, 1 - (med or 30) / 30) if med is not None else 0.0
    return {"checks": len(hist), "pass_rate": round(rate, 3),
            "median_s": med, "score": round(100 * (0.7 * rate + 0.3 * lat_score))}


def _record(w: dict, today: str, v: dict):
    hist = w.setdefault("history", [])
    hist.append({"date": today, "pass": bool(v.get("pass")),
                 "median_s": v.get("median_s")})
    del hist[:-30]


# ---------------------------------------------------------------- state
def load_state(cfg):
    p = os.path.join(sdir(cfg), "watched.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"watched": {}, "needs_ok": {}, "rejected": {}}


def save_state(cfg, st):
    p = os.path.join(sdir(cfg), "watched.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def ledger(cfg, rec: dict):
    rec = dict(rec, ts=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    with open(os.path.join(sdir(cfg), "ledger.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


# ---------------------------------------------------------------- one run
def run(cfg: dict, io: dict, dry: bool = True, today: str | None = None) -> dict:
    """One watch run. Dry-run is the default: nothing is written, priced,
    allowlisted, or notified, and unpriced models are never called.

    io callables (supplied by an adapter):
      catalog() -> list of OpenRouter catalog entries
      queues() -> {target_name: {"id": ..., "models": [{"id","model",...}]}}
      key() -> {"allowed_models": [...], "model_access_mode": ...} or None
               (None = router has no allow list)
      allowlist(router_model) -> bool        (optional; auto-allowlist only)
      pricing() -> {provider: {model: ...}} or None (None = no pricing gate)
      set_price(provider, model) -> bool     (price the model $0)
      set_models(queue_id, models) -> bool
      send(model, prompt) -> (status, text, seconds)
      note(text) -> anything                  (optional notification)
    """
    today = today or datetime.now().strftime("%Y-%m-%d")
    st = load_state(cfg)
    watched = st.setdefault("watched", {})
    needs_ok = st.setdefault("needs_ok", {})
    rejected = st.setdefault("rejected", {})
    report = {"date": today, "dry": dry, "found": [], "needs_ok": [], "added": [],
              "removed": [], "failed_smoke": [], "kept": [], "allowlisted": [],
              "would_allowlist": [], "pruned_needs_ok": []}
    catalog = io["catalog"]()
    if not catalog:
        report["error"] = "catalog unavailable"
        return report
    by_id = {m.get("id"): m for m in catalog}
    queues = io["queues"]()
    report["before"] = {n: queue_models(queues.get(n) or {}) for n in targets_of(cfg)}
    key = io["key"]()
    prov = cfg.get("provider", "openrouter")
    for mid in list(needs_ok):  # prune stale parks: gone, watched, or already allowed
        if mid not in by_id or mid in watched or allowed(router_id(cfg, mid), key):
            report["pruned_needs_ok"].append(mid)
            needs_ok.pop(mid, None)

    def change(kind, mid, target_name, why, smoke_v=None):
        rec = {"action": kind, "model": router_id(cfg, mid), "target": target_name, "why": why}
        if smoke_v:
            rec["smoke"] = {k: smoke_v[k] for k in ("ok", "of", "median_s")}
        if not dry:
            ledger(cfg, rec)
            word = "added to the end of" if kind == "add" else "removed from"
            extra = (f" (smoke {smoke_v['ok']}/{smoke_v['of']}, {smoke_v['median_s']}s)"
                     if smoke_v else "")
            if io.get("note"):
                rec["note"] = io["note"](f"{router_id(cfg, mid)} {word} {target_name}: {why}{extra}")
        return rec

    def set_models(target_name, models):
        q = queues.get(target_name)
        if dry:
            q["models"] = models
            return True
        ok = io["set_models"](q["id"], models)
        if ok:
            q["models"] = models
        return ok

    # 1. re-check watched models
    for mid, w in list(watched.items()):
        m = by_id.get(mid)
        why = None
        if m is None:
            why = "gone from OpenRouter"
        elif not is_free(m):
            why = "no longer free"
        else:
            v = smoke(router_id(cfg, mid), io["send"], cfg)
            _record(w, today, v)
            if v["pass"]:
                w["fail_days"], w["last_ok"] = 0, today
                report["kept"].append({"model": mid, "smoke": v})
            else:
                if w.get("last_fail") != today:
                    w["fail_days"] = int(w.get("fail_days", 0)) + 1
                    w["last_fail"] = today
                report["failed_smoke"].append({"model": mid, "fail_days": w["fail_days"], "smoke": v})
                if w["fail_days"] >= int(cfg.get("remove_after_fail_days", 3)):
                    why = f"failed the smoke test {w['fail_days']} days running"
        if why:
            for tn in list(w.get("targets") or w.get("combos") or []):
                r = remove_from_queue(queues.get(tn) or {}, router_id(cfg, mid))
                if r["changed"] and set_models(tn, r["models"]):
                    report["removed"].append(change("remove", mid, tn, why))
            watched.pop(mid, None)

    # 2. new candidates
    cands = find_candidates(catalog, queues, cfg, watched)
    report["found"] = [{k: c[k] for k in ("id", "stealth", "strong", "context")} for c in cands]
    pricing = io["pricing"]()
    allowlisted = 0
    for c in cands:
        mid, rm = c["id"], c["router_model"]
        if not allowed(rm, key):
            # auto-allowlist: zero price re-verified at allowlist time; capped; never removes
            if (cfg.get("auto_allowlist") and io.get("allowlist")
                    and allowlisted < int(cfg.get("max_allowlist_per_run", 6))
                    and is_free(by_id.get(mid) or {})):
                if dry:
                    report["would_allowlist"].append(mid)
                    continue
                if io["allowlist"](rm):
                    allowlisted += 1
                    key.setdefault("allowed_models", []).append(rm)
                    needs_ok.pop(mid, None)
                    rec = {"action": "allowlist", "model": rm, "target": None,
                           "why": "auto-allowlist zero-priced free model"}
                    ledger(cfg, rec)
                    if io.get("note"):
                        rec["note"] = io["note"](
                            f"{rm} auto-allowlisted on {cfg.get('allow_list_key')} "
                            f"(zero-priced; smoke test next)")
                    report["allowlisted"].append(rec)
                else:
                    report.setdefault("errors", []).append(f"allowlist {mid}")
                    needs_ok.setdefault(mid, today)
                    report["needs_ok"].append(mid)
                    continue
            else:
                needs_ok.setdefault(mid, today)
                report["needs_ok"].append(mid)
                continue
        targets = [cfg["primary_target"]]
        if c["strong"] and cfg.get("strong_target"):
            targets.append(cfg["strong_target"])
        targets = [t for t in targets
                   if t in queues
                   and watch_count(queues[t]) < int(cfg.get("max_added_per_target", 6))]
        if not targets:
            continue
        if pricing is not None:
            priced = mid.lower() in {k.lower() for k in (pricing.get(prov) or {})}
            if not priced and not dry:
                if not io["set_price"](prov, mid):
                    report.setdefault("errors", []).append(f"price {mid}")
                    continue                      # never call an unpriced model
            if not priced and dry:
                report.setdefault("would_price", []).append(mid)
                continue                          # dry run never calls an unpriced model
        v = smoke(rm, io["send"], cfg)
        if not v["pass"]:
            rejected[mid] = {"date": today, "smoke": {k: v[k] for k in ("ok", "of", "median_s")}}
            report["failed_smoke"].append({"model": mid, "new": True, "smoke": v})
            continue
        added_to = []
        for t in targets:
            r = append_to_queue(queues[t], rm, prov)
            if r["changed"] and set_models(t, r["models"]):
                why = ("new stealth model" if c["stealth"] else "new free model") + (
                    ", strong reasoning" if t == cfg.get("strong_target") else "")
                report["added"].append(change("add", mid, t, why, v))
                added_to.append(t)
        if added_to:
            watched[mid] = {"added": today, "targets": added_to, "fail_days": 0,
                            "last_ok": today, "stealth": c["stealth"], "strong": c["strong"],
                            "history": [{"date": today, "pass": True,
                                         "median_s": v.get("median_s")}]}
            rejected.pop(mid, None)
    report["after"] = {n: queue_models(queues.get(n) or {}) for n in targets_of(cfg)}
    report["reliability"] = {mid: reliability(w) for mid, w in watched.items()}
    if not dry:
        save_state(cfg, st)
    return report
