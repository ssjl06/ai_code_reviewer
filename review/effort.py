"""Deterministic, session-local reasoning-effort policy (not a review verdict)."""
from __future__ import annotations

import re

ENV_KEY = "CLAUDE_CODE_EFFORT_LEVEL"
CONCRETE_LEVELS = ("low", "medium", "high", "xhigh", "max")
LEVELS = CONCRETE_LEVELS + ("auto", "default")
TASK_KEYS = ("review_effort", "quality_context_effort", "quality_verify_effort",
             "mention_effort", "summary_effort", "conclusion_effort", "submit_effort")
# All levels an automatic task may select, including both sides of conditional routing.
# A conclusion with auto/inherit reuses the already validated primary session.
_AUTO_LEVELS = {
    "review_effort": ("low",),
    "mention_effort": ("low", "high"),
    "quality_context_effort": ("high",),
    "quality_verify_effort": ("high",),
    "summary_effort": ("low",),
    "submit_effort": ("low",),
}
# A low-effort mention is deliberately a narrow allowlist, not a guess based on length.
_ACK = re.compile(r"(?:hi|hello|thanks|thank you|thank you very much|"
                  r"고마워(?:요)?|감사(?:합니다|해요)?|안녕(?:하세요)?|"
                  r"수고(?:했어|했어요|하셨습니다)|확인(?:했어|했어요|했습니다))[.!~！。\s]*",
                  re.I)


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
            for level in _AUTO_LEVELS.get(key, ()):
                require(key + "=auto", level)


def simple_mention(mention: dict, bot: str, targets) -> bool:
    """Only a plain greeting/acknowledgment without a code/issue/task context is low."""
    if (mention.get("kind") != "general" or mention.get("command") or targets
            or mention.get("ids") or not bot):
        return False
    body = (mention.get("body") or "").strip()
    return bool(re.fullmatch(r"@" + re.escape(bot) + r"\s+" + _ACK.pattern,
                             body, re.I))


def select_effort(cfg: dict, task: str, chunk: dict, parent: str = "high") -> str:
    """Resolve a requested effort for this subprocess; never pass kit 'auto' to Claude.

    An inherited conclusion keeps its original session's level, not the global default.
    Other inherited tasks use the global effort, which defaults to low.
    """
    setting = _configured_effort(cfg, task)
    if setting == "inherit":  # conclusion inherits its actual primary session
        return parent
    if setting != "auto":
        return setting
    if task == "review_effort":
        return "low"  # low-first discovery; independent verification handles difficult candidates
    if task == "mention_effort":
        return "low" if chunk.get("simple_mention") else "high"
    if task in ("summary_effort", "submit_effort"):
        return "low"
    if task == "conclusion_effort":
        return parent
    return "high"  # whole-PR context and independent finding verification


def with_effort(env: dict, level: str) -> dict:
    """Copy, never mutate the shared environment of concurrent sessions."""
    out = dict(env)
    if level == "default":
        out.pop(ENV_KEY, None)  # leave Claude/backend defaults unchanged
    else:
        out[ENV_KEY] = level
    return out
