"""CLI. Dry-run is the default; pass --apply to mutate the router.

    modelwatch --config modelwatch.yaml            # report only
    modelwatch --config modelwatch.yaml --apply    # allowlist/price/add/remove

Prints the run report as JSON (model ids, counts, latencies; no keys).
Exit code 1 if the catalog was unavailable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import core
from .adapters import make_io


def main(argv=None):
    ap = argparse.ArgumentParser(prog="modelwatch", description=__doc__)
    ap.add_argument("--config", help="YAML or JSON config (defaults otherwise)")
    ap.add_argument("--adapter", choices=["json", "litellm", "omniroute"],
                    help="override the adapter named in the config")
    ap.add_argument("--apply", action="store_true",
                    help="actually mutate the router (default: dry-run report only)")
    ap.add_argument("--force", action="store_true",
                    help="run even when the config has enabled: false")
    args = ap.parse_args(argv)

    cfg = core.load_cfg(args.config)
    if args.adapter:
        cfg["adapter"] = args.adapter
    if not cfg["enabled"] and not args.force:
        print(json.dumps({"skipped": "disabled in config"}))
        return 0
    rep = core.run(cfg, make_io(cfg), dry=not args.apply)
    if args.apply:
        p = os.path.join(core.sdir(cfg), "last_run.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1)
    print(json.dumps(rep, indent=1))
    return 0 if "error" not in rep else 1


if __name__ == "__main__":
    sys.exit(main())
