"""Deterministic, session-local reasoning-effort policy (not a review verdict)."""
from __future__ import annotations

ENV_KEY = "CLAUDE_CODE_EFFORT_LEVEL"
CONCRETE_LEVELS = ("low", "medium", "high", "xhigh", "max")
LEVELS = CONCRETE_LEVELS + ("auto", "default")
TASK_KEYS = ("review_effort", "quality_context_effort", "quality_verify_effort",
             "mention_effort", "summary_effort", "conclusion_effort", "submit_effort")
# Legacy auto settings use the same low effort as the default.
AUTO_LEVEL = "low"


def _configured_effort(cfg: dict, task: str) -> str:
    setting = cfg.get(task, "inherit")
    if setting == "inherit" and task != "conclusion_effort":
        return cfg.get("effort", "low")
    return setting


def validate_effort(cfg: dict) -> None:
    """Reject unsupported settings before starting a session or publishing pending."""
    supported = cfg["effort_supported_levels"]
    if (not isinstance(supported, list)
            or any(level not in CONCRETE_LEVELS for level in supported)
            or len(set(supported)) != len(supported)):
        raise ValueError("effort_supported_levels must be a list of distinct values from "
                         + ", ".join(CONCRETE_LEVELS))

    if cfg["effort"] not in LEVELS:
        raise ValueError("effort must be " + ", ".join(LEVELS))
    for key in TASK_KEYS:
        if cfg[key] not in LEVELS + ("inherit",):
            raise ValueError("%s must be %s or inherit" % (key, ", ".join(LEVELS)))

    def require(key: str, level: str) -> None:
        if level not in supported:
            raise ValueError("%s requires unsupported effort %r; effort_supported_levels=%s"
                             % (key, level, supported))

    if cfg["effort"] in CONCRETE_LEVELS:
        require("effort=" + cfg["effort"], cfg["effort"])
    for key in TASK_KEYS:
        setting = _configured_effort(cfg, key)
        if setting in CONCRETE_LEVELS:
            require(key + "=" + setting, setting)
        elif setting == "auto":
            require(key + "=auto", AUTO_LEVEL)


def select_effort(cfg: dict, task: str, chunk: dict, parent: str = "low") -> str:
    """Resolve a requested effort for this subprocess; never pass kit 'auto' to Claude.

    Auto always resolves to low, regardless of task or diff signals. Explicit
    concrete settings still take precedence. An inherited conclusion keeps its
    primary session's level; other inherited tasks use the global effort.
    """
    setting = _configured_effort(cfg, task)
    if setting == "inherit":  # conclusion inherits its actual primary session
        return parent
    return AUTO_LEVEL if setting == "auto" else setting


def with_effort(env: dict, level: str) -> dict:
    """Copy, never mutate the shared environment of concurrent sessions."""
    out = dict(env)
    if level == "default":
        out.pop(ENV_KEY, None)  # leave Claude/backend defaults unchanged
    else:
        out[ENV_KEY] = level
    return out
