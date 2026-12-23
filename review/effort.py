"""Deterministic, session-local reasoning-effort policy (not a review verdict)."""
from __future__ import annotations

import os
import re

from review.diff_split import DOC_EXT, MARKER, SRC_EXT, priority, split_hunks

ENV_KEY = "CLAUDE_CODE_EFFORT_LEVEL"
CONCRETE_LEVELS = ("low", "medium", "high", "xhigh", "max")
LEVELS = CONCRETE_LEVELS + ("auto", "default")
TASK_KEYS = ("review_effort", "quality_context_effort", "quality_verify_effort",
             "mention_effort", "summary_effort", "conclusion_effort", "submit_effort")
# All levels an automatic task may select, including both sides of conditional routing.
# A conclusion with auto/inherit reuses the already validated primary session.
_AUTO_LEVELS = {
    "review_effort": ("low", "high"),
    "mention_effort": ("low", "high"),
    "quality_context_effort": ("high",),
    "quality_verify_effort": ("high",),
    "summary_effort": ("low",),
    "submit_effort": ("low",),
}
# Low is reserved for small, single-file changes without recognizable risk signals.
LOW_MAX_CHANGED_LINES = 40
LOW_MAX_TOKENS = 2000
LOW_MAX_HUNKS = 4

_RISK_PATH = re.compile(
    r"(?:^|[/_.-])(?:auth(?:entication|orization)?|security|crypto|credential|"
    r"password|gpu|cuda|mpi|nccl|rdma|memory|allocator|atomic|thread|"
    r"concurrency|sync|lock|mutex|semaphore|network)(?:[/_.-]|$)", re.I)
_RISK_CODE = re.compile(
    r"\b(?:cuda\w*|nccl\w*|mpi_\w*|nvml\w*|pthread_\w*|"
    r"__global__|__device__|__shared__|__syncthreads\w*|"
    r"atomic\w*|mutex\w*|semaphore\w*|lock_guard|unique_lock|"
    r"scoped_lock|lock|unlock|try_lock|spinlock|condition_variable|"
    r"compare_exchange\w*|fetch_(?:add|sub|and|or|xor)|fence|wait|notify\w*|"
    r"thread\w*|async\w*|barrier\w*|"
    r"malloc|calloc|realloc|free|new|delete|memcpy|memmove|memset|"
    r"nullptr|reinterpret_cast|const_cast|dynamic_cast|sizeof|size_t|"
    r"shared_ptr|unique_ptr|weak_ptr|std::move|"
    r"auth\w*|crypto\w*|password\w*|credential\w*|"
    r"permission\w*|token\w*|exec\w*|eval|"
    r"if|for|while|switch|throw|try|catch|goto)\b"
    r"|^\s*#\s*(?:include|define|if\w*|elif|else|endif|pragma)\b"
    r"|\b\w+\s*\*\s*\w+|->|\b\w+\s*\[", re.I | re.M)

# A low-effort mention is deliberately a narrow allowlist, not a guess based on length.
_ACK = re.compile(r"(?:hi|hello|thanks|thank you|thank you very much|"
                  r"고마워(?:요)?|감사(?:합니다|해요)?|안녕(?:하세요)?|"
                  r"수고(?:했어|했어요|하셨습니다)|확인(?:했어|했어요|했습니다))[.!~！。\s]*",
                  re.I)


def _configured_effort(cfg: dict, task: str) -> str:
    setting = cfg.get(task, "inherit")
    if setting == "inherit" and task != "conclusion_effort":
        return cfg.get("effort", "auto")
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


def _review_effort(chunk: dict) -> str:
    diff = chunk.get("diff") or ""
    files = chunk.get("files") or []
    if (len(files) != 1 or chunk.get("has_rechecks") or chunk.get("cut")
            or MARKER in diff or chunk.get("est_tokens", LOW_MAX_TOKENS + 1) > LOW_MAX_TOKENS):
        return "high"
    path = files[0]
    ext = os.path.splitext(path.lower())[1]
    # Headers can change public interfaces; CUDA and shell/config/build changes get high.
    if (priority(path) not in (0, 2, 3) or ext not in SRC_EXT | DOC_EXT
            or ext in (".cu", ".cuh", ".h", ".hpp", ".sh") or _RISK_PATH.search(path)):
        return "high"
    header, hunks = split_hunks(diff)
    if (not hunks or len(hunks) > LOW_MAX_HUNKS
            or re.search(r"^(?:rename from |old mode |new mode |new file mode 100755)", header, re.M)):
        return "high"
    rows = [row for hunk in hunks for row in hunk.splitlines()[1:]]
    changed = sum(row.startswith(("+", "-")) for row in rows)
    # Inspect both changed and nearby context lines; a removed lock is also risky.
    if not 0 < changed <= LOW_MAX_CHANGED_LINES:
        return "high"
    code = "\n".join(row[1:] for row in rows if row.startswith(("+", "-", " ")))
    code += "\n" + "\n".join(hunk.splitlines()[0].partition(" @@")[2] for hunk in hunks)
    if _RISK_CODE.search(code):
        return "high"
    return "low"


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
    Other inherited tasks use the global effort, which defaults to per-task auto.
    """
    setting = _configured_effort(cfg, task)
    if setting == "inherit":  # conclusion inherits its actual primary session
        return parent
    if setting != "auto":
        return setting
    if task == "review_effort":
        return _review_effort(chunk)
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
