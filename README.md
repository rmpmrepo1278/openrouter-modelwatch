# openrouter-modelwatch

[![CI](https://github.com/rmpmrepo1278/openrouter-modelwatch/actions/workflows/ci.yml/badge.svg)](https://github.com/rmpmrepo1278/openrouter-modelwatch/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE) [![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

Daily watch for new free and stealth OpenRouter models: zero-price verified, smoke-tested, appended to your LLM router fallback queue (OmniRoute, LiteLLM, or plain JSON). Dry-run by default.

New free models appear on OpenRouter all the time — `:free` variants and
unannounced "stealth"/cloaked models (`openrouter/<codename>`). They make
great fallback legs, but checking the catalog by hand every day doesn't
scale, and blindly adding untested models to a fallback chain is how a
chain ends up hanging on a dead endpoint.

`modelwatch` runs once a day (cron/systemd timer — your schedule) and:

1. **Discovers** candidates from the OpenRouter catalog: every listed price
   is **zero** (a missing/unparsable price is *not* free), and the model is
   a `:free` variant or stealth/cloaked, text in/out, context ≥ 32k,
   tool-calling supported, ≥ 8B when the id names a size. `openrouter/auto`
   and `openrouter/free` are skipped. Stealth first, then newest.
2. **Gates** on your router key's model allow list. With `auto_allowlist`
   on (opt-in), a zero-priced candidate is added to the allow list itself —
   price re-verified at that moment, capped at 6 additions per run, entries
   are only ever added. With it off, the candidate is parked as `needs_ok`
   for a human.
3. **Prices it $0 in the router before any call**, so an unpriced model can
   never trip a key's usage limit and block the whole key.
4. **Smoke-tests** it: 3 short prompts (READY / 17+25 / capital of France).
   Pass = ≥ 2 correct **and** median latency ≤ 30s.
5. **Appends** passing models to the *end* of your fallback queue — after
   the last cloud leg, before trailing local legs; existing order is never
   touched. Strong reasoning models (stealth or ≥ 100B, with reasoning
   support) also join an optional second "hard" queue. Watch-added legs are
   capped (default 6 per queue) so an all-down chain stays short.
6. **Re-checks daily** and removes a watch-added model when it vanishes
   from the catalog, stops being free, or fails the smoke test 3 days
   running. Only models this tool added are ever removed.

Every add/remove/allowlist lands in an append-only `ledger.jsonl`, and can
optionally POST to a webhook (any `{"text": ...}` receiver — Slack,
Discord-via-relay, ntfy, your own script).

**Dry-run is the default.** Nothing is mutated, priced, allowlisted, or
notified until you pass `--apply`.

## Quickstart

```bash
pipx install git+https://github.com/rmpmrepo1278/openrouter-modelwatch  # until PyPI publish
# or from a clone: pip install .   # stdlib-only core; add [yaml] for YAML config
cp config.example.yaml modelwatch.yaml   # edit targets/adapter
modelwatch --config modelwatch.yaml            # dry-run report (JSON)
modelwatch --config modelwatch.yaml --apply    # do it
```

No router yet? The default `json` adapter keeps the queue in a JSON file
you can feed to anything, and smoke-tests candidates directly against
OpenRouter:

```bash
export OPENROUTER_API_KEY=...        # only used for smoke calls
modelwatch --config examples/json.yaml --apply
cat .modelwatch/router.json          # your fallback list, watch legs included
```

Schedule it daily, e.g. cron:

```cron
40 10 * * *  cd /path/to/modelwatch && modelwatch --config modelwatch.yaml --apply >> modelwatch.log 2>&1
```

Sample dry-run report (trimmed):

```json
{"date": "2026-12-23", "dry": true,
 "found": [{"id": "vendor/model:free", "stealth": false, "strong": false, "context": 131072}],
 "added": [], "removed": [], "needs_ok": [],
 "reliability": {"vendor/kept:free": {"checks": 12, "pass_rate": 0.917, "median_s": 4.2, "score": 90}}}
```

Alerts: set `webhook_format: slack|discord|telegram|ntfy|generic` in config.
Telegram chat id comes from `MODELWATCH_TELEGRAM_CHAT_ID`. See
[`examples/github-action.yml`](examples/github-action.yml) for a daily
GitHub Actions run with state kept in the Actions cache.

Reliability: every smoke check is kept in state (last 30). The report
scores each watched model 0-100 from pass rate and median latency, so a
flaky free leg is visible before it hits 3 fail days and gets removed.

## Adapters

| Adapter | Queue mapping | Allow list / $0 pricing | Smoke endpoint |
|---|---|---|---|
| `json` | queues in a JSON file you sync however you like | in the same file | any OpenAI-compatible URL (`smoke_base_url`) |
| `litellm` | each target is a LiteLLM `model_name` group; watch legs are `watch-` deployments via `/model/new` + `/model/delete` | n/a (catalog zero-price check still applies) | `smoke_base_url` (recommended: OpenRouter directly) or the proxy |
| `omniroute` | OmniRoute combos via `/api/combos` | `/api/keys` allow list + `/api/pricing`, with pre-mutation backups and read-back verification | router or `smoke_base_url`; responses without `x-omniroute-provider` count as failures |

Secrets are read from environment variables only (names configurable:
`OPENROUTER_API_KEY`, `LITELLM_API_KEY`, `OMNIROUTE_API_KEY`,
`MODELWATCH_WEBHOOK_URL`). Nothing secret is written to state, the ledger,
or the report.

## Configuration

See [`config.example.yaml`](config.example.yaml) — every key is documented
there. The defaults are the production values this tool was extracted
from: 32k min context, tools required, 8B floor, smoke ≥2/3 with ≤30s
median, 6 watch legs per queue, removal after 3 fail days,
auto-allowlist **off** until you turn it on.

## State

In `state_dir` (default `.modelwatch/`): `watched.json` (models this tool
added, fail-day counters, `needs_ok` parks, smoke rejections),
`ledger.jsonl` (append-only add/remove/allowlist record), `last_run.json`
(last applied run's report), plus adapter backups where applicable.

## Development

```bash
python -m unittest discover -s tests -v   # mock catalog/router; no network, no secrets
```

## Origin

Extracted from a homelab setup where it has run daily against OmniRoute,
keeping a free-model fallback queue current without manual catalog checks.
The core is router-agnostic; the OmniRoute adapter is the original wiring,
generalized. Authored by Muse.

## License

MIT — see [LICENSE](LICENSE).
