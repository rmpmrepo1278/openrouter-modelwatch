"""Tests: mock catalog + mock router only. No network, no secrets."""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from modelwatch import core  # noqa: E402
from modelwatch.adapters import json_output, litellm, omniroute  # noqa: E402


def model(mid, prompt="0", completion="0", ctx=131072, tools=True, created=100,
          name=None, desc="", reasoning=False, modalities=("text", "text")):
    params = (["tools"] if tools else []) + (["reasoning"] if reasoning else [])
    return {"id": mid, "name": name or mid, "description": desc, "created": created,
            "context_length": ctx,
            "pricing": {"prompt": prompt, "completion": completion},
            "architecture": {"input_modalities": [modalities[0]],
                             "output_modalities": [modalities[1]]},
            "supported_parameters": params}


def cfg(tmp, **over):
    c = core.load_cfg()
    c.update({"state_dir": tmp, "primary_target": "free-fallback",
              "strong_target": "hard", "allow_list_key": "free-key"})
    c.update(over)
    return c


def queues():
    return {"free-fallback": {"id": "c1", "models": [
                {"id": "base", "model": "openrouter/base/model", "providerId": "openrouter"},
                {"id": "local", "model": "openai-compatible-chat-local/x",
                 "providerId": "local"}]},
            "hard": {"id": "c2", "models": [
                {"id": "base", "model": "openrouter/base/model", "providerId": "openrouter"}]}}


ANSWERS = [("READY", "READY"), ("17 + 25", "42"), ("capital of France", "Paris")]


def good_send(model_id, prompt):
    for needle, ans in ANSWERS:
        if needle in prompt:
            return 200, ans, 1.0
    return 200, "?", 1.0


def bad_send(model_id, prompt):
    return 500, "", 0.5


class FakeRouter:
    def __init__(self, catalog, send=good_send, allowed_models=(), priced=()):
        self.catalog = catalog
        self.q = queues()
        self.allowed = list(allowed_models)
        self.pricing = {"openrouter": {m: {"input": 0} for m in priced}}
        self.send = send
        self.notes = []
        self.allowlist_calls = []
        self.set_price_calls = []

    def io(self):
        return {
            "catalog": lambda: copy.deepcopy(self.catalog),
            "queues": lambda: self.q,
            "key": lambda: {"allowed_models": list(self.allowed),
                            "model_access_mode": "allowlist"},
            "allowlist": self._allowlist,
            "pricing": lambda: copy.deepcopy(self.pricing),
            "set_price": self._set_price,
            "set_models": self._set_models,
            "send": self.send,
            "note": lambda text: self.notes.append(text) or "ok",
        }

    def _allowlist(self, rm):
        self.allowlist_calls.append(rm)
        self.allowed.append(rm)
        return True

    def _set_price(self, provider, mid):
        self.set_price_calls.append(mid)
        self.pricing.setdefault(provider, {})[mid] = {"input": 0, "output": 0}
        return True

    def _set_models(self, qid, models):
        for q in self.q.values():
            if q["id"] == qid:
                q["models"] = models
                return True
        return False

    def models(self, name="free-fallback"):
        return [m["model"] for m in self.q[name]["models"]]


class Selection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.c = cfg(self.tmp)

    def cand(self, catalog, watched=None):
        return [c["id"] for c in core.find_candidates(catalog, queues(), self.c, watched or {})]

    def test_free_variant_and_stealth_selected_stealth_first_newest(self):
        cat = [model("acme/big-70b:free", created=300),
               model("openrouter/stealth-owl", created=100),
               model("openrouter/stealth-fox", created=200),
               model("acme/named", name="Cloaked Model", created=400)]
        # stealth first (newest among them), then :free variants
        self.assertEqual(self.cand(cat),
                         ["acme/named", "openrouter/stealth-fox",
                          "openrouter/stealth-owl", "acme/big-70b:free"])

    def test_paid_or_unpriced_never_selected(self):
        cat = [model("acme/paid:free", prompt="0.000001"),
               model("acme/half:free", completion="0.1"),
               {"id": "acme/noprice:free", "context_length": 99999,
                "supported_parameters": ["tools"]},
               model("acme/extra:free")]
        cat[-1]["pricing"]["image"] = "0.01"
        self.assertEqual(self.cand(cat), [])

    def test_filters(self):
        cat = [model("acme/small-2b:free"),                 # < 8B in id
               model("acme/short:free", ctx=8192),          # context
               model("acme/notools:free", tools=False),     # tools
               model("acme/img:free", modalities=("image", "text")),
               model("openrouter/auto"), model("openrouter/free"),
               model("acme/plain"),                          # neither :free nor stealth
               model("acme/ok-8b:free")]
        self.assertEqual(self.cand(cat), ["acme/ok-8b:free"])

    def test_already_queued_or_watched_skipped(self):
        cat = [model("base/model:free"), model("acme/seen:free")]
        # router id openrouter/base/model:free is not queued; watched one is skipped
        self.assertEqual(self.cand(cat, {"acme/seen:free": {}}), ["base/model:free"])

    def test_strong_needs_reasoning(self):
        self.assertTrue(core.is_strong(model("openrouter/owl", reasoning=True), self.c))
        self.assertFalse(core.is_strong(model("openrouter/owl"), self.c))
        self.assertTrue(core.is_strong(model("acme/huge-405b:free", reasoning=True), self.c))
        self.assertFalse(core.is_strong(model("acme/mid-70b:free", reasoning=True), self.c))


class QueueOps(unittest.TestCase):
    def test_append_before_trailing_local(self):
        q = queues()["free-fallback"]
        r = core.append_to_queue(q, "openrouter/acme/new:free")
        self.assertTrue(r["changed"])
        self.assertEqual([m["model"] for m in r["models"]],
                         ["openrouter/base/model", "openrouter/acme/new:free",
                          "openai-compatible-chat-local/x"])
        self.assertTrue(r["models"][1]["id"].startswith("watch-"))

    def test_append_existing_is_noop_and_remove_only_watch_legs(self):
        q = queues()["free-fallback"]
        self.assertFalse(core.append_to_queue(q, "openrouter/base/model")["changed"])
        r = core.remove_from_queue(q, "openrouter/base/model")  # not a watch leg
        self.assertFalse(r["changed"])


class Smoke(unittest.TestCase):
    def test_judge_pass_and_latency_gate(self):
        c = cfg(tempfile.mkdtemp())
        ok = [{"ok": True, "s": 1, "status": 200}] * 2 + [{"ok": False, "s": 1, "status": 500}]
        self.assertTrue(core.judge(ok, c)["pass"])
        slow = [{"ok": True, "s": 40, "status": 200}] * 3
        self.assertFalse(core.judge(slow, c)["pass"])
        self.assertFalse(core.judge([{"ok": False, "s": None, "status": 0}] * 3, c)["pass"])

    def test_smoke_prompts(self):
        c = cfg(tempfile.mkdtemp())
        self.assertTrue(core.smoke("m", good_send, c)["pass"])
        self.assertFalse(core.smoke("m", bad_send, c)["pass"])


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_add_flow_prices_before_smoke_and_appends(self):
        calls = []

        def send(mid, prompt):
            calls.append(("send", mid))
            return good_send(mid, prompt)

        r = FakeRouter([model("acme/new-70b:free")], send=send,
                       allowed_models=["openrouter/acme/new-70b:free"])
        orig_price = r._set_price
        r._set_price = lambda p, m: calls.append(("price", m)) or orig_price(p, m)
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual([a["model"] for a in rep["added"]],
                         ["openrouter/acme/new-70b:free"])
        self.assertEqual(calls[0][0], "price")  # priced $0 before any call
        self.assertEqual(r.models()[1], "openrouter/acme/new-70b:free")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "ledger.jsonl")))
        self.assertTrue(r.notes)

    def test_dry_run_is_default_and_mutates_nothing(self):
        r = FakeRouter([model("acme/new-70b:free")])  # not allowlisted, not priced
        rep = core.run(cfg(self.tmp, auto_allowlist=True), r.io(), today="2026-12-13")
        self.assertTrue(rep["dry"])
        self.assertEqual(rep["would_allowlist"], ["acme/new-70b:free"])
        self.assertEqual(r.allowlist_calls, [])
        self.assertEqual(r.set_price_calls, [])
        self.assertNotIn("openrouter/acme/new-70b:free", r.models())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "watched.json")))

    def test_needs_ok_without_auto_allowlist(self):
        r = FakeRouter([model("acme/new-70b:free")])
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual(rep["needs_ok"], ["acme/new-70b:free"])
        self.assertEqual(rep["added"], [])

    def test_auto_allowlist_capped_per_run(self):
        cat = [model(f"acme/m{i}-70b:free", created=i) for i in range(8)]
        r = FakeRouter(cat)
        rep = core.run(cfg(self.tmp, auto_allowlist=True, max_allowlist_per_run=6),
                       r.io(), dry=False, today="2026-12-13")
        self.assertEqual(len(rep["allowlisted"]), 6)
        self.assertEqual(len(r.allowlist_calls), 6)

    def test_failed_smoke_not_added(self):
        r = FakeRouter([model("acme/new-70b:free")], send=bad_send,
                       allowed_models=["openrouter/acme/new-70b:free"])
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual(rep["added"], [])
        self.assertEqual(rep["failed_smoke"][0]["model"], "acme/new-70b:free")

    def test_strong_model_also_joins_strong_target(self):
        r = FakeRouter([model("openrouter/owl", reasoning=True)],
                       allowed_models=["openrouter/openrouter/owl"])
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual(sorted(a["target"] for a in rep["added"]),
                         ["free-fallback", "hard"])

    def test_watch_cap_per_target(self):
        q = queues()
        for i in range(6):
            q["free-fallback"]["models"].insert(
                1, {"id": f"watch-x{i}", "model": f"openrouter/x{i}:free"})
        r = FakeRouter([model("acme/new-70b:free")],
                       allowed_models=["openrouter/acme/new-70b:free"])
        r.q = q
        rep = core.run(cfg(self.tmp, strong_target=None), r.io(),
                       dry=False, today="2026-12-13")
        self.assertEqual(rep["added"], [])

    def _seed_watched(self, mid="acme/old-70b:free"):
        st = {"watched": {mid: {"added": "2026-12-01", "targets": ["free-fallback"],
                                "fail_days": 0, "last_ok": "2026-12-01"}},
              "needs_ok": {}, "rejected": {}}
        with open(os.path.join(self.tmp, "watched.json"), "w") as f:
            json.dump(st, f)
        return mid

    def _router_with_watched(self, catalog, send=good_send):
        r = FakeRouter(catalog, send=send)
        r.q["free-fallback"]["models"].insert(
            1, {"id": "watch-old", "model": "openrouter/acme/old-70b:free"})
        return r

    def test_removed_when_gone_or_no_longer_free(self):
        self._seed_watched()
        r = self._router_with_watched([])
        # empty catalog is an error run, so use an unrelated catalog entry
        r.catalog = [model("acme/other-70b:free")]
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual([x["why"] for x in rep["removed"]], ["gone from OpenRouter"])
        self.assertNotIn("openrouter/acme/old-70b:free", r.models())

        self._seed_watched()
        r = self._router_with_watched([model("acme/old-70b:free", prompt="0.1")])
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual([x["why"] for x in rep["removed"]], ["no longer free"])

    def test_removed_after_three_fail_days_not_before(self):
        self._seed_watched()
        r = self._router_with_watched([model("acme/old-70b:free")], send=bad_send)
        for day in ("2026-12-11", "2026-12-12"):
            rep = core.run(cfg(self.tmp), r.io(), dry=False, today=day)
            self.assertEqual(rep["removed"], [])
        rep = core.run(cfg(self.tmp), r.io(), dry=False, today="2026-12-13")
        self.assertEqual(len(rep["removed"]), 1)
        self.assertIn("3 days", rep["removed"][0]["why"])

    def test_catalog_unavailable(self):
        r = FakeRouter([])
        rep = core.run(cfg(self.tmp), r.io(), dry=False)
        self.assertEqual(rep["error"], "catalog unavailable")


class Adapters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_json_adapter_roundtrip(self):
        c = cfg(self.tmp, adapter="json", allow_list_key=None,
                json_path=os.path.join(self.tmp, "router.json"),
                smoke_base_url="https://example.invalid/api")
        catalog = {"data": [model("acme/new-70b:free")]}

        def transport(method, url, body, headers):
            if "models" in url and method == "GET":
                return 200, catalog, {}
            prompt = body["messages"][0]["content"]
            _, text, _ = good_send(body["model"], prompt)
            return 200, {"choices": [{"message": {"content": text}}]}, {}

        io = json_output.make_io(c, transport=transport)
        rep = core.run(c, io, dry=False, today="2026-12-13")
        self.assertEqual(len(rep["added"]), 1)
        with open(c["json_path"]) as f:
            saved = json.load(f)
        models = [m["model"] for m in saved["queues"]["free-fallback"]["models"]]
        self.assertIn("openrouter/acme/new-70b:free", models)
        self.assertIn("acme/new-70b:free", saved["pricing"]["openrouter"])

    def test_litellm_adapter_add_and_remove_watch_only(self):
        c = cfg(self.tmp, adapter="litellm", allow_list_key=None)
        deps = [{"model_name": "free-fallback",
                 "litellm_params": {"model": "openrouter/base/model"},
                 "model_info": {"id": "base"}}]
        calls = []

        def transport(method, url, body, headers):
            calls.append((method, url, body))
            if url.endswith("/model/info"):
                return 200, {"data": copy.deepcopy(deps)}, {}
            if url.endswith("/model/new"):
                deps.append({"model_name": body["model_name"],
                             "litellm_params": body["litellm_params"],
                             "model_info": body["model_info"]})
                return 200, {}, {}
            if url.endswith("/model/delete"):
                deps[:] = [d for d in deps if d["model_info"]["id"] != body["id"]]
                return 200, {}, {}
            if url.endswith("/chat/completions"):
                _, text, _ = good_send(body["model"], body["messages"][0]["content"])
                return 200, {"choices": [{"message": {"content": text}}]}, {}
            if "openrouter.ai" in url:
                return 200, {"data": [model("acme/new-70b:free")]}, {}
            return 404, {}, {}

        io = litellm.make_io(c, transport=transport)
        rep = core.run(c, io, dry=False, today="2026-12-13")
        self.assertEqual(len(rep["added"]), 1)
        self.assertEqual(len(deps), 2)
        self.assertTrue(deps[1]["model_info"]["id"].startswith("watch-"))
        # now the model vanishes: only the watch deployment is deleted
        io2 = litellm.make_io(c, transport=lambda m, u, b, h: (
            (200, {"data": [model("acme/other-70b:free", prompt="0.1")]}, {})
            if "openrouter.ai" in u else transport(m, u, b, h)))
        rep = core.run(c, io2, dry=False, today="2026-12-14")
        self.assertEqual(len(rep["removed"]), 1)
        self.assertEqual([d["model_info"]["id"] for d in deps], ["base"])

    def test_omniroute_adapter_allowlist_price_add(self):
        c = cfg(self.tmp, adapter="omniroute", auto_allowlist=True)
        state = {"combos": [{"id": "c1", "name": "free-fallback", "models": []},
                            {"id": "c2", "name": "hard", "models": []}],
                 "keys": [{"id": "k1", "name": "free-key", "allowedModels": []}],
                 "pricing": {}}

        def transport(method, url, body, headers):
            if url.endswith("/api/combos") and method == "GET":
                return 200, {"combos": copy.deepcopy(state["combos"])}, {}
            if "/api/combos/" in url:
                combo = next(x for x in state["combos"] if x["id"] == url.rsplit("/", 1)[1])
                combo["models"] = body["models"]
                return 200, {}, {}
            if url.endswith("/api/keys") and method == "GET":
                return 200, {"keys": copy.deepcopy(state["keys"])}, {}
            if "/api/keys/" in url:
                state["keys"][0]["allowedModels"] = body["allowedModels"]
                return 200, {}, {}
            if url.endswith("/api/pricing") and method == "GET":
                return 200, copy.deepcopy(state["pricing"]), {}
            if url.endswith("/api/pricing"):
                for prov, models in body.items():
                    state["pricing"].setdefault(prov, {}).update(models)
                return 200, {}, {}
            if url.endswith("/chat/completions"):
                _, text, _ = good_send(body["model"], body["messages"][0]["content"])
                return (200, {"choices": [{"message": {"content": text}}]},
                        {"x-omniroute-provider": "openrouter"})
            if "openrouter.ai" in url:
                return 200, {"data": [model("acme/new-70b:free")]}, {}
            return 404, {}, {}

        io = omniroute.make_io(c, transport=transport)
        rep = core.run(c, io, dry=False, today="2026-12-13")
        self.assertEqual(len(rep["allowlisted"]), 1)
        self.assertEqual(len(rep["added"]), 1)
        self.assertEqual(state["keys"][0]["allowedModels"],
                         ["openrouter/acme/new-70b:free"])
        self.assertEqual(state["pricing"]["openrouter"]["acme/new-70b:free"]["input"], 0)
        # backups were written before mutation
        self.assertTrue(any(n.startswith("combos-backup-")
                            for n in os.listdir(self.tmp)))


if __name__ == "__main__":
    unittest.main()


class TestAlertsReliability(unittest.TestCase):
    def test_webhook_presets(self):
        from modelwatch.adapters.base import webhook_payload
        self.assertEqual(webhook_payload("discord", "hi")[0], {"content": "Model watch: hi"})
        self.assertEqual(webhook_payload("telegram", "hi", "42")[0]["chat_id"], "42")
        self.assertIsNone(webhook_payload("ntfy", "hi")[0])
        self.assertEqual(webhook_payload("slack", "hi")[0], {"text": "Model watch: hi"})

    def test_reliability_score(self):
        from modelwatch import core
        w = {"history": [{"pass": True, "median_s": 3.0}] * 9 + [{"pass": False, "median_s": None}]}
        r = core.reliability(w)
        self.assertEqual(r["checks"], 10)
        self.assertEqual(r["pass_rate"], 0.9)
        self.assertGreater(r["score"], 85)
        self.assertIsNone(core.reliability({})["score"])
