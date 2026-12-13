"""Router adapters. Each returns the io dict consumed by core.run()."""
from . import json_output, litellm, omniroute

ADAPTERS = {"json": json_output.make_io, "litellm": litellm.make_io,
            "omniroute": omniroute.make_io}


def make_io(cfg, transport=None):
    name = cfg.get("adapter", "json")
    if name not in ADAPTERS:
        raise ValueError(f"unknown adapter {name!r}; choose from {sorted(ADAPTERS)}")
    return ADAPTERS[name](cfg, transport=transport)
