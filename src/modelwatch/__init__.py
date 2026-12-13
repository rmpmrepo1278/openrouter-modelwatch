"""openrouter-modelwatch: discover new free/stealth OpenRouter models,
smoke-test them, and append the passing ones to your fallback queue."""
from .core import (DEFAULTS, append_to_queue, find_candidates, is_free,
                   is_stealth, is_strong, judge, load_cfg, remove_from_queue,
                   run, smoke)

__version__ = "0.1.0"
__all__ = ["DEFAULTS", "append_to_queue", "find_candidates", "is_free",
           "is_stealth", "is_strong", "judge", "load_cfg",
           "remove_from_queue", "run", "smoke", "__version__"]
