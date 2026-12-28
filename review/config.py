"""Configuration loader: defaults.json, then an optional file, then overrides."""

import json
import os
import sys
from typing import Any, Dict, Optional

from review.effort import validate_effort

# Absolute path of the kit root (the parent of the `review/` package).
KIT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULTS_PATH = os.path.join(KIT_DIR, "config", "defaults.json")
# Turns past the explore budget: the denied overrun calls plus the answer itself.
TURN_MARGIN = 4


def _read_json_object(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("config file must contain a JSON object: %s" % path)
    return data


def _check_known(defaults: Dict[str, Any], layer: Dict[str, Any]) -> None:
    for key in layer:
        if key not in defaults:
            raise KeyError(key)


# Keys removed from defaults.json: still accepted in an old config file or override, ignored with a warning.
_RETIRED_KEYS = {
    "deny_limit": "use deny_repeat_limit / deny_total_limit",
    "review_small_attempt_timeout_s": "use review_attempt_timeout_s",
    "review_small_max_tokens": "remove it (no replacement; the first-attempt timeout no longer depends on chunk size)",
}


def _drop_retired(layer: Dict[str, Any]) -> Dict[str, Any]:
    kept = {}
    for key, value in layer.items():
        if key in _RETIRED_KEYS:
            print("ai-review: warning: config key %s is no longer used and is ignored; %s"
                  % (key, _RETIRED_KEYS[key]), file=sys.stderr, flush=True)
        else:
            kept[key] = value
    return kept


def load_config(
    path: Optional[str] = None, overrides: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Return a Config dict: defaults, shallow-merged with `path`, then `overrides`.

    Any key that is not present in defaults.json raises KeyError(key).
    """
    config = _read_json_object(DEFAULTS_PATH)
    if path is not None:
        layer = _drop_retired(_read_json_object(path))
        _check_known(config, layer)
        config.update(layer)
    if overrides:
        overrides = _drop_retired(overrides)
        _check_known(config, overrides)
        config.update(overrides)
    if config["publish_mode"] not in ("native", "compact", "report"):
        raise ValueError("publish_mode must be native, compact or report")
    _validate_quality(config)
    seconds = config["final_summary_timeout_s"]
    if type(seconds) is not int or not 0 <= seconds <= 300:
        raise ValueError("final_summary_timeout_s must be an integer in [0, 300]")
    for key, hi in (("conclusion_max_turns", 10), ("submit_max_turns", 10),
                    ("conclusion_timeout_s", 1800), ("submit_timeout_s", 1800)):
        if type(config[key]) is not int or not 1 <= config[key] <= hi:
            raise ValueError("%s must be an integer in [1, %d]" % (key, hi))
    seconds = config["review_attempt_timeout_s"]
    if type(seconds) is not int or not 0 <= seconds <= 3600:
        raise ValueError("review_attempt_timeout_s must be an integer in [0, 3600]")
    validate_effort(config)
    return _fit_turns(config)


def _fit_turns(config: Dict[str, Any]) -> Dict[str, Any]:
    """Raise max_turns to explore_budget + TURN_MARGIN (with a warning) so the answer fits."""
    need = config["explore_budget"] + TURN_MARGIN
    if config["max_turns"] < need:
        print("ai-review: warning: max_turns %s < explore_budget + %d; using %d"
              % (config["max_turns"], TURN_MARGIN, need), file=sys.stderr, flush=True)
        config["max_turns"] = need
    return config


def _validate_quality(cfg: Dict[str, Any]) -> None:
    if cfg["quality_mode"] not in ("off", "shadow", "enforce"):
        raise ValueError("quality_mode must be off, shadow or enforce")
    limits = {"quality_min_changed_lines": (1, 10000000),
              "quality_context_chars": (1000, 30000),
              "quality_session_s": (1, 1800),
              "quality_explore_budget": (1, 50),
              "quality_verify_budget_s": (0, 3600),
              "quality_max_candidates": (1, 256),
              "quality_batch_size": (1, 16)}
    for k, (lo, hi) in limits.items():
        if type(cfg[k]) is not int or not lo <= cfg[k] <= hi:
            raise ValueError("%s must be an integer in [%d, %d]" % (k, lo, hi))
