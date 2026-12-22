"""Opt-in quiet publication: one mutable report, independent commit-status gate.

Normal pushes create no submitted review or inline comment. Native mention receipts
remain durable, and can be replayed if the report or status update failed.
"""
from review.github_api import GitHubError
from review.render import parse_state
from review.validate import normalize_state
from review.mention.ledger import ledger_event


def begin(gh, head, base):
    gh.assert_current(head, base)
    gh.review_status(head, "pending", "AI review in progress")


def publish(gh, bot, head, base, event, body):
    gh.assert_current(head, base)
    state = parse_state(body)
    if state is None:
        raise GitHubError(422, "missing report ledger")
    if event == "APPROVE" and (state.get("sha") != head or state.get("review_base") != base
                               or state.get("complete") is not True or state.get("approvable") is not True
                               or state.get("recheck_pending")
                               or ledger_event(normalize_state(state), True, False) != "APPROVE"):
        raise GitHubError(409, "approval does not match completed head/base")
    posted = gh.upsert_report(bot, body)
    gh.assert_current(head, base)
    # Old native change requests are lifted only on a fresh, valid approval.
    if event == "APPROVE":
        gh.dismiss_change_requests(bot, "최신 AI 검토를 통과하여 이전 AI 변경 요청을 해제합니다.")
    gh.assert_current(head, base)
    gh.review_status(head, "success" if event == "APPROVE" else "failure",
                     "AI review passed" if event == "APPROVE" else
                     ("AI review: changes requested" if event == "REQUEST_CHANGES" else "AI review: approval withheld"),
                     posted.get("html_url") or "")
    return posted


def refresh(gh, bot, head, base, prev):
    """A same-head rerun recovers the gate without another LLM call. A newer mention
    receipt is authoritative, even if its report update did not previously succeed."""
    entry = gh.latest_state_entry(bot)
    state = parse_state((entry or {}).get("body"))
    if state is None or state.get("sha") != head or state.get("review_base") != base:
        raise GitHubError(409, "no current report ledger")
    event = ledger_event(prev, prev.get("complete") is True and not prev.get("recheck_pending"), False)
    return publish(gh, bot, head, base, event, entry["body"])
