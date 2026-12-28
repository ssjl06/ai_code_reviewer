# ai-review — AI pull-request review on air-gapped self-hosted runners

ai-review reviews GitHub Enterprise Server (GHES) pull requests with Claude Code (`claude -p`)
talking to an open-weight model (default `deepseek-v4-flash`). The model is served by vLLM
behind LiteLLM. Reviews run on self-hosted GitHub Actions runners, are posted by a bot account,
and are written in Korean.

- **Read-only reviewer.** The model can only read, search and run read-only `git` commands
  inside the PR checkout. No file edits, no network tools, no paths outside the repository.
- **Deterministic verdict.** The model only reports findings. Python code computes the result:
  - `REQUEST_CHANGES`: a critical/major finding with confidence ≥ 80.
  - `COMMENT`: the run could not review everything.
  - `APPROVE`: otherwise.
- **Content-based incremental review.** Later pushes review only lines not reviewed before.
  Squash, rebase, force-push and merging main cost no LLM call. Earlier findings follow their
  code and are re-checked.
- **Bounded cost.** The diff is split into chunks, with up to 3 `claude` sessions in parallel.
  Each session has a 60-turn limit and a tool budget, and the chunks must finish within
  300 minutes, Korean re-asks within 5 more (job limit 360 minutes). A chunk gets
  `min(60 min, deadline / rounds - 10 min)` plus a bounded conclusion (default at most 120 s + 90 s), where a round
  is one batch of 3 chunks, and exploring stops 5 minutes (at most a quarter of the limit) before
  that limit. A 2,000-line PR gets the full 60 minutes per chunk. A 20,000-line PR gets less: 23
  chunks get about 27 minutes each, and 40 chunks about 11 minutes with about 8.5 of them to
  explore, so such a PR is covered but not reviewed in depth.
- **Visible process.** The Actions log shows every LLM request, tool call and timing. The PR
  gets one review with inline comments.

This README is the integration guide. Details live in:

| Document | Content |
|---|---|
| [`docs/runbook.md`](docs/runbook.md) | Operations: prerequisites, secrets, verdict rules, incremental behaviour, log symbols, troubleshooting, pending runner checks |
| [`docs/superpowers/specs/2026-10-18-ai-code-review-design.md`](docs/superpowers/specs/2026-10-18-ai-code-review-design.md) | Design spec (authoritative): security model, state marker, scope rules, verdict |
| [`install.sh`](install.sh) | Installs or updates the kit in a target repository |
| [`templates/ai-review.yml`](templates/ai-review.yml) | Workflow that `install.sh` puts into each target repository |
| [`docs/litellm-config.example.yaml`](docs/litellm-config.example.yaml) | LiteLLM in front of vLLM |
| [`examples/buggy-pr/`](examples/buggy-pr/README.md) | Fixture PR with planted defects, used for the smoke test |

---

## 1. How it works

The kit is not run from a central repository. `install.sh` copies it into each target
repository as `.github/ai-review/`, next to the workflow `.github/workflows/ai-review.yml`.
Each PR runs the workflow and the kit from its own checkout. The workflow runs on
`opened`, `synchronize`, `reopened` and `ready_for_review`; draft PRs are skipped, and marking
a draft ready for review triggers a run. It also runs when the bot is mentioned (`@<bot>`) in a PR
comment, review or inline comment: one job per PR at a time, a mention waits for a running review
and a push cancels a mention being handled. Commands: `/철회`, `/지침`, `/지침수정`, `/지침삭제`
(see `docs/runbook.md`, section Mentions).

```
pull_request event (target repo)
  └─ .github/workflows/ai-review.yml (from the PR head)
        self-hosted runner, bash (login shell may be tcsh)
        0. fail at once when vars.AI_REVIEW_BOT_NAME is empty
        1. checkout PR head (fetch-depth 0, persist-credentials false, bot PAT)
        2. cd .github/ai-review
           python3 -E -s -m review --repo "$GITHUB_WORKSPACE" --pr N
             ├─ github_api   read the previous bot review → state marker
             ├─ scope        base...head diff, keep hunks with not-yet-reviewed lines
             ├─ diff_split   prioritized chunks (≤ chunk_max_tokens, ≤ max_chunks);
             │               files under .github/ai-review/ are never reviewed
             ├─ claude_runner  one `claude -p` per chunk (≤ concurrency in parallel)
             │     agent/pr-reviewer.md, config/settings.json, hooks/guard.py,
             │     --json-schema config/review-schema.json, stream-json → Actions log
             ├─ aggregate    merge, dedupe, match the issue ledger, verdict
             └─ github_api   post one review (+ state marker); dismiss the old
                             REQUEST_CHANGES only when the new verdict is APPROVE
        3. upload stream.jsonl, guard-audit.jsonl, review.json as artifacts
```

Only the Python parent process holds the bot PAT. The `claude` child gets the following
environment, built from scratch:
- an empty temporary `CLAUDE_CONFIG_DIR`
- the LiteLLM URL and key as `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`
- the model name in every model variable
- `PATH`, `HOME` and the locale

It never receives a GitHub token.

**Trust model (accepted trade-off).** The workflow runs the PR's own copy of the workflow
and of the kit. A PR author can therefore change the review rules, the prompt or the guard
in that PR, or change the workflow to read the bot PAT. This is accepted for a trusted team.
Branch protection with a required human approval is still recommended, and the bot's verdict
stays advisory.

## 2. Repository layout

```
install.sh                       installs/updates the kit in a target repository
templates/ai-review.yml          workflow installed as .github/workflows/ai-review.yml
agent/pr-reviewer.md             reviewer instructions and rubric (Korean)
config/defaults.json             thresholds, limits, timeouts, exclude globs
config/review-schema.json        JSON schema of one chunk's output
config/settings.json             Claude Code permissions + PreToolUse guard hook
review/                          Python stdlib-only orchestrator (entry: python3 -m review)
  cli.py, cli_util.py            entry point, flow, deadline
  scope.py, hunks.py, fingerprint.py, seen.py, previous.py, state_fit.py
                                 content-based incremental scope and state marker
  diff_split.py                  diff parsing, chunking, priorities
  claude_cmd.py, claude_runner.py, stream_log.py
                                 claude command/env, timeouts, resume fallback, live log
  prompt.py, aggregate.py, validate.py, render.py, failure.py
                                 prompt, verdict, output validation, PR text
  github_api.py, gitutil.py      GHES REST client, git helpers
  hooks/guard.py                 path boundary, git-only Bash, exploration budget, audit log
tests/                           unittest suite with fake `claude` and fake GitHub (not installed)
examples/buggy-pr/               smoke-test fixture
```

In a target repository, after `install.sh`:

```
.github/workflows/ai-review.yml  the workflow (from templates/; yours to edit)
.github/ai-review/               installed kit: review/, agent/, config/,
                                 README.md, VERSION (kit git sha), .gitignore
```

## 3. Requirements

**Runner** (each self-hosted runner that can pick up the job)
- Claude Code ≥ 2.1.302, installed offline and on `PATH` for a **non-login bash**. Set `PATH` in
  the runner service environment (systemd unit or runner `.env`), not only in tcsh rc files.
- Python ≥ 3.9 and git ≥ 2.31. The kit has no pip dependencies.
- Network: GHES and the LiteLLM endpoint only. No SSH needed. Everything goes over HTTPS with the PAT.

**GHES**
- `actions/checkout@v4` and `actions/upload-artifact@v3.2.2-node20` must be available. On an
  air-gapped instance, sync them with actions-sync. `upload-artifact@v4` is not supported on GHES.
- A **bot account** with write access to the target repositories, and a PAT for it with the
  `repo` scope (classic), or (fine-grained) contents read **and write** (the bot pushes
  guideline commits to the PR branch) and pull requests read and write.
- The three secrets and the repository variable `AI_REVIEW_BOT_NAME` of section 4, at
  repository or organization level.

**Workstation** (where you run `install.sh`)
- bash, git, and a clone of this kit repository plus a clone of the target repository.

**LLM**
- Any endpoint that speaks the Anthropic Messages API. Normally LiteLLM in front of vLLM; see
  `docs/litellm-config.example.yaml`.
- The model must handle tool use and JSON-schema structured output.
- Context should be ≥ ~128k tokens. Otherwise lower `chunk_max_tokens`.

## 4. Installation

1. **Install the kit into the target repository** from a clone of this repository:
   ```bash
   ./install.sh /path/to/target-repo
   ```
   - It replaces `<target>/.github/ai-review/` with `review/`, `agent/` and `config/` from this
     kit, plus a short `README.md`, a `VERSION` file (the kit's git sha) and a `.gitignore`.
   - It writes `<target>/.github/workflows/ai-review.yml` from `templates/ai-review.yml` only if
     that file does not exist yet. Pass `--force-workflow` to overwrite it.
   - It touches nothing else in the target.
2. **Check the workflow.** At the top of `.github/workflows/ai-review.yml`, edit `runs-on`
   (default `[self-hosted]`) and, if needed, the `env:` values `AI_REVIEW_MODEL`, `MAX_CHUNKS`
   and `CONCURRENCY`.
3. **Create the secrets**, at repository level or as organization secrets the repository can use:

   | Secret | Value |
   |---|---|
   | `AI_REVIEW_BOT_PAT` | PAT of the bot account (reviews are posted as this identity) |
   | `AI_REVIEW_LLM_API_KEY` | LiteLLM key |
   | `AI_REVIEW_LLM_BASE_URL` | LiteLLM base URL, e.g. `https://litellm.internal:4000` |

   Also create the repository (or organization) **variable** `AI_REVIEW_BOT_NAME`, the login of
   the bot account (used to find its earlier reviews and to recognise mentions). It is a variable,
   not a secret, and it is required: while it is empty the workflow's first step fails, so every
   review fails (and every comment containing `@` would start a job). Set `MENTION_SINCE` in
   the workflow `env:` to the installation time (UTC, ISO 8601).
   Mentions are described in `docs/runbook.md`, section Mentions.
4. **Commit and open a PR:**
   ```bash
   cd /path/to/target-repo
   git add .github/ai-review .github/workflows/ai-review.yml
   git commit -m "ci: install AI review kit"
   ```
   The PR that adds the kit is already reviewed by it. The files under `.github/ai-review/` are
   excluded from review (`exclude_globs`); the workflow file is reviewed like any other file.
5. **Branch protection.** Require a human approval. The bot's approval is advisory: prompt
   injection inside a PR can make the model under-report, and a PR author can change the
   workflow or the kit in their PR (section 1, trust model).
6. **Verify** (section 8) before turning it on for many repositories.

**Updating.** Pull this kit repository, re-run `./install.sh /path/to/target-repo`, review the
diff under `.github/ai-review/` and commit it. Your workflow file is kept; compare it with
`templates/ai-review.yml` and pass `--force-workflow` if you want the new template.

**Local changes.** Do not edit `.github/ai-review/` by hand: the next `install.sh` run replaces
it. Change the kit repository instead (or keep a fork of it per team) and re-install.

## 5. Replacing an existing AI review

Steps for migrating a repository from another review bot or workflow:

1. **Disable the old workflow** in the same PR that installs the kit, so two bots never
   review the same PR.
2. **Use a separate bot account, or reuse the old one.** The kit only reads reviews whose author
   is `AI_REVIEW_BOT_NAME` and whose body has a valid `<!-- ai-review-state {"v": 3 ...} -->`
   marker (a v2 marker is migrated on first read). Other reviews, including the old bot's, are
   ignored. So the first run on an open PR is a full review.
3. **Old blocking reviews.** The kit dismisses only its own `REQUEST_CHANGES` reviews. Dismiss the
   old bot's change requests by hand, or let authors re-request review.
4. **Rules and language.**
   - Reviewer behaviour lives in `agent/pr-reviewer.md` and `config/defaults.json` of the kit
     repository, and is copied into each target as `.github/ai-review/`.
   - Port house rules from the old system there and re-run `install.sh`: focus areas, severity
     rubric, exclude globs.
   - Because each PR runs its own copy, a PR author can change these rules in their PR. Watch
     for diffs under `.github/ai-review/` in human review (they are not AI-reviewed), or use
     CODEOWNERS on that path.
   - The PR text is Korean. User-facing strings live in `review/render.py`,
     `review/aggregate.py` and `agent/pr-reviewer.md`.
5. **Different LLM backend.** Point `AI_REVIEW_LLM_BASE_URL` at any Anthropic-compatible endpoint.
   For OpenAI-compatible servers, put LiteLLM in between. Set `AI_REVIEW_MODEL` in the workflow's
   `env:`. Then re-check section 8, items 5–7.

## 6. Configuration

All keys are in `config/defaults.json`. Unknown keys are rejected. Override them:
- with `--config extra.json` (a JSON object merged over the defaults);
- with `--set key=<json>` on the CLI (takes precedence over the file);
- with the workflow `env:` values `AI_REVIEW_MODEL`, `MAX_CHUNKS` and `CONCURRENCY` (passed as
  the model and `--set max_chunks=... --set concurrency=...`).

| Key | Default | Meaning |
|---|---|---|
| `model` | `deepseek-v4-flash` | model name sent to LiteLLM |
| `effort` / per-task effort keys | `low` / `inherit` | reasoning effort of each Claude subprocess; see below |
| `chunk_max_tokens` | 20000 | chunk size (estimated as characters / 3.5) |
| `max_chunks` | 40 | ceiling on chunks per run, so a large PR is not cut off; in practice `deadline_s` limits how many run, and chunks past it stay unreviewed for the next run |
| `recheck_max_chars` | 8000 | characters of recheck context per chunk, on top of its diff: the lines around each open issue shown again on every new head. The first issue of a chunk is always shown, with less context if needed; a later one that does not fit is rechecked on the next run |
| `concurrency` | 3 | parallel `claude` sessions |
| `max_turns` | 30 | turns per session; raised (with a warning) to at least `explore_budget + 4` |
| `explore_budget` | 20 | Read/Grep/Glob/Bash calls per session; all calls past the limit are denied without aborting the session; the last permitted tool result tells the model to submit StructuredOutput |
| `deny_repeat_limit` | 3 | denials of the identical call (same tool and input; Bash whitespace ignored) per session; the 3rd closes exploration for that session but leaves StructuredOutput available. Env `AI_REVIEW_DENY_REPEAT_LIMIT` |
| `deny_total_limit` | 20 | rule denials of any kind per session; the 21st closes exploration the same way. A denied call never uses the explore budget, and its message says so and names the allowed tool to use instead (Read, Glob, Grep, read-only git), so different honest mistakes do not end the exploration (each denied call still costs a turn). Each chunk's Actions log line lists what was denied, e.g. `[c2] 거부된 호출 7건: make×3 cat×2 Read(저장소 밖)×2`. The old `deny_limit` key is ignored with a warning. Env `AI_REVIEW_DENY_TOTAL_LIMIT` |
| `llm_timeout_ms` / `bash_timeout_ms` | 600000 / 60000 | per request / per git command |
| `chunk_timeout_s` / `fallback_timeout_s` | 3600 / 600 | ceiling per chunk / Korean re-ask, and the conclusion's share. The scheduling limit is `min(chunk_timeout_s, deadline_s / rounds - fallback_timeout_s)`, at least 300 s, where rounds is chunks / `concurrency` rounded up. The common first-attempt cap and time left can reduce this further. The first attempt and the conclusion share one absolute end, limit + `fallback_timeout_s` after the chunk starts and never past the deadline: the conclusion also has a separate total cap of fallback_timeout_s from the end of exploration; unused exploration time is not carried over. Exploring stops `min(5 min, limit / 4)` before that limit, so never at the start (at 225 s of a 300 s limit): the guard denies further exploration, leaving the same session able to answer |
| `review_attempt_timeout_s` | 3000 | Hard wall-clock cap for every initial review subprocess, regardless of diff size. Set 0 to disable this additional cap. The chunk and overall deadlines can shorten it. Not used for mentions, context, verification, translation or summary. |
| `conclusion_max_turns` / `submit_max_turns` | 2 / 2 | turn caps for the first conclusion-only resume and the final submit-only retry; both have no exploration tools |
| `conclusion_timeout_s` / `submit_timeout_s` | 600 / 240 | per-resume wall-clock caps, not additive. With the full default fallback window, the conclusion gets up to 400 s and leaves at least 200 s for a final submit-only retry |
| `deadline_s` | 18000 | whole run (300 min; the job's `timeout-minutes` is 360, leaving 60 min for checkout and posting). The deadline-derived upper bound is further shortened by the common first-attempt cap. A chunk is not started with under 60 s left: it ends `incomplete` with `deadline` and the next run reviews it. Korean re-asks run after every chunk has finished, `concurrency` at a time, each limited by `fallback_timeout_s` and by 5 min past the deadline, which leaves 15 min of the job for checkout and posting. Raise both together |
| `block_severities`, `block_confidence` | critical, major; 80 | what blocks |
| `min_confidence` | 50 | findings below this are dropped |
| `mention_explore_budget` | 20 | tool calls per mention session |
| `mention_session_s` / `mention_deadline_s` / `mention_publish_reserve_s` | 600 / 1500 / 120 | seconds: one mention session / the whole mention phase / kept back for publishing |
| `mention_conversation_chars` / `mention_code_lines` / `mention_rules_chars` | 12000 / 40 / 6000 | conversation, code context lines and guideline text shown to a mention session |
| `rules_max_chars` | 6000 | ceiling on the guideline text |
| `mention_since` | `""` | mentions older than this (UTC, ISO 8601) are ignored; a non-empty environment variable `AI_REVIEW_MENTION_SINCE` (the workflow passes `MENTION_SINCE` that way) overrides it; a malformed value ends the mention phase with exit 1 |
| `mention_head_tries` / `mention_head_delay_s` | 10 / 3 | after its own guideline push, the mention phase reads the PR up to this many times, this many seconds apart, until the API shows the pushed head |
| `exclude_globs` | vendor, third_party, lock files, generated code, `.github/ai-review/**`, `.github/ai-review-rules/**` | never reviewed |

### Reasoning effort by task

The runner selects effort separately for every Claude subprocess and passes the resolved
level via `CLAUDE_CODE_EFFORT_LEVEL` in its isolated child environment. This works for
scheduled reviews and DRY_RUN / `review.local` without changing the review scope, tool
budgets, timeouts, quality-gate criteria or blocking thresholds. No extra LLM call is used
to classify a task.

| Config key | Default | Behaviour with legacy global `effort=auto` |
|---|---|---|
| `effort` | `low` | Global policy for inherited task settings |
| `effort_supported_levels` | `["low","high","xhigh","max"]` | Concrete effort levels supported by the configured backend |
| `review_effort` | `inherit` | `low` for all initial review chunks (including CUDA, multi-file and large diffs) |
| `quality_context_effort` | `inherit` | `low` for the whole-PR context analysis |
| `quality_verify_effort` | `inherit` | `low` for independent finding verification |
| `mention_effort` | `inherit` | `low` for all mentions, including code questions and commands |
| `summary_effort` | `inherit` | `low` for PR-wide synthesis, Korean translation/reformatting and guideline overflow path selection |
| `conclusion_effort` | `low` | Finish with existing evidence without tools; set `inherit` to keep the primary effort or choose a supported level |
| `submit_effort` | `low` | Final brief StructuredOutput retry if the first conclusion has no usable answer |

The default allowlist includes `low`, `high`, `xhigh` and `max`. Some DeepSeek V4.1
chat templates reject `medium` with HTTP 400 even if a proxy accepts the enum, so
the kit rejects it before starting any review or setting a pending status. If a
different backend is verified to support medium, explicitly configure
`effort_supported_levels=["low","medium","high","xhigh","max"]`. No model-name
guessing or silent remapping is performed. The list accepts only distinct concrete
levels; all explicitly requested levels and all possible selections of active
`auto` policies must be in it. For example, a high-only backend can use
`effort_supported_levels=["high"]` and `effort=high` with inherited task settings.
Set both `conclusion_effort` and `submit_effort` to `inherit` (or a supported level) explicitly when the backend does not support low. An empty list is valid with only `default` policies.

`default` omits the kit's effort environment variable, preserving
the Claude CLI/backend default behaviour. Task keys may use `inherit` (global policy,
except conclusion which inherits its actual primary session). The legacy value `auto` always resolves to `low`, even when set on an individual task
and the global value is explicitly set to another level. Invalid values fail configuration
validation. The kit's `auto` is not Claude's own `auto` option.

Both the default and legacy `effort=auto` use low for every task, including verification,
context, mentions, synthesis and retries. Neither diff complexity nor task type
automatically raises effort. The default exploration cap is 20 tool calls and 30 turns; the
reviewer should submit as soon as it has enough evidence, not exhaust the cap.
Each first review attempt has the same 50-minute (3000 s) wall-clock cap, regardless
of diff size. With the full budget, the guard stops new exploration calls after
45 minutes (2700 s), leaving 5 minutes for the model to finish and submit.
The scheduling limit or remaining deadline can shorten both times. For example,
with the default settings, 23 chunks get at most 1650 s each and 40 get 685 s.
If the first attempt cannot submit a result, a resumable session gets a shared
600 s fallback window. The runner reserves one third of the available time for
the final submit-only retry, up to `submit_timeout_s`. With the defaults, the
conclusion can use up to 400 s of its configured 600 s. If it uses all 400 s,
the final retry has 200 s left; if the conclusion ends earlier, the retry can
use up to 240 s. Both retries run without exploration tools, and the overall
deadline can shorten the window. These limits are ceilings, not waits.
Both legacy keys are ignored with a warning in config files and CLI overrides.
Remove `review_small_max_tokens` without replacing it: the first-attempt timeout
no longer depends on chunk size. Remove `review_small_attempt_timeout_s` and use
`review_attempt_timeout_s` only if you want to change the timeout for all diffs.
If essential context or a valid review is missing, the result cannot approve; do not treat a timeout as evidence of complete coverage.
These are subprocess caps, not a whole-PR latency guarantee (queueing, multiple
chunks, optional verification and publishing add time).
Independent candidate verification uses low effort by default; opt in to high with
`--set quality_verify_effort=high` only when explicitly needed.
Verification cannot discover defects omitted by the initial review; use an explicit
high review effort (and adjust the exploration cap if needed) for particularly
sensitive repositories. Explicit task and global effort settings still take precedence.

Example opt-in mixed-effort config (or edit the corresponding keys in the workflow via `--set`):

```json
{
  "effort_supported_levels": ["low", "high", "xhigh", "max"],
  "review_effort": "auto",
  "quality_context_effort": "high",
  "quality_verify_effort": "high",
  "mention_effort": "auto",
  "summary_effort": "low",
  "conclusion_effort": "low",
  "submit_effort": "low"
}
```

Force high for the review only: `--set review_effort=high`. Force all inherited tasks
high: `--set effort=high`. Disable this kit's effort override for inherited tasks:
`--set effort=default` (also reset any explicit task override if needed). Keep the same
config/overrides in CI and pre-push review. Changing effort affects newly scheduled
sessions; it does not itself invalidate the server's existing review ledger or force a
re-review of an unchanged head. Local `--previous-run` already rejects configuration
changes.

Every session start log includes the **requested** effort (e.g. `[c1] ... effort=high`).
The kit's tests verify subprocess arguments/environment using fake Claude; whether
the installed CLI and the internal LiteLLM/vLLM/model honor those levels must be
checked on the runner (see the runbook). Do not infer effective reasoning effort from
the log alone.

### Candidate verification and large-PR precision mode

For a PR with at least `quality_min_changed_lines` added + removed textual lines
(default 1,000; ignored/binary files excluded), the reviewer now shares a bounded,
deterministic inventory of the **whole PR** (including deletes/renames and already
reviewed files). A short read-only context session can summarize related interfaces,
intent and cross-file assumptions. Its output is explicitly untrusted context, not
an instruction or a new review scope; the original incremental scope is unchanged.

After chunk review, a **fresh, independent read-only session** verifies new finding
candidates in batches (most severe first). Below the large-PR threshold, the kit
skips the context session and verifies only candidates that can block under the
configured severity/confidence thresholds or allege critical/security risk. A small
PR with no eligible high-risk candidate incurs no verification call. Both paths
use low by default (also for legacy auto), or high when explicitly requested. It seeks counterexamples in the calling
code, invariants and related changes, then classifies each candidate:

| Verification | Publication policy (`enforce`) |
|---|---|
| `confirmed` / `supported` | Keep original finding and severity/confidence |
| `speculative` | Remove only non-blocking, non-critical, non-security candidates; keep potential blockers and high-risk security/critical allegations |
| `refuted` | Remove only if a nonempty reason and quoted evidence are supplied and every evidence line matches the pinned head |
| `unverified`, missing, malformed, duplicate ID, forged evidence, timeout, not selected | Keep original finding |

Exact source matching prevents fabricated locations from automatically suppressing
an issue, but does not prove that the verifier's semantic argument is correct.
The verifier is another session of the same model, not a ground-truth oracle.
No candidate is dropped just because the PR is large or the verifier ran out of
time. Existing issue links (`same_as` and exact re-reports), previous rechecks, coverage status and the
deterministic aggregate's blocking threshold/state v3 are unchanged. Suppression
occurs before aggregate so suppressed findings are not put into the issue ledger.
A primary partial/failed chunk never becomes an approval through verification.
If the audit artifact cannot be written, the original findings are kept.

| Key | Default | Meaning |
|---|---:|---|
| `quality_mode` | `shadow` | `off`: no extra stages; `shadow`: record proposed suppressions without applying them; `enforce`: apply verified suppressions |
| `quality_min_changed_lines` | 1000 | Added + removed lines in entire textual PR to enable context analysis and all-candidate verification |
| `quality_context_chars` | 12000 | Inventory rows/sample character budget; omitted files are counted |
| `quality_session_s` | 300 | Total seconds per context/verification session incl. fallback |
| `quality_explore_budget` | 12 | Read-only exploration tool calls per extra session |
| `quality_verify_budget_s` | 1200 | Maximum time reserved within the existing overall review deadline (at most 12% of remaining time; no reservation on short deadlines) |
| `quality_max_candidates` | 64 | Max candidates sent to verifier per run, not a comment cap; excess findings remain |
| `quality_batch_size` | 8 | Candidates per session; respects existing concurrency |

The context session uses at most 4% of the remaining deadline and its session cap.
The existing Korean re-ask grace may use part of the verifier reserve. Small PR
verification is bounded by the remaining overall deadline and
`quality_verify_budget_s`; unchanged PRs and small PRs without high-risk candidates
do not trigger extra verification calls. Rule/prompt tightening applies to all PRs
(including `off`); `shadow` only disables filtering, not the verification or context analysis.

The default is shadow. For initial evaluation, keep `--set quality_mode=shadow`
and compare with the previous version on representative PRs.

**Audit without artifact upload.** When quality verification is active, the Review
step (also local dry-run and pre-push review) always emits one
`[main] quality-audit candidate <JSON>` log line per eligible candidate,
including candidates that could not be verified or exceeded the verification
budget. Each contains the pinned head, candidate ID, original normalized finding
(including detail and suggestion), verifier level and reason, evidence file/line
references, policy disposition, and actual suppression outcome. A final
`[main] quality-audit summary <JSON>` counts all candidates, received decisions,
proposed and applied suppressions, kept candidates, verifier levels (including
missing decisions), and policy outcomes. Shadow proposals, invalid refutation
evidence, high-risk speculation and artifact-write rollback are distinguishable
from actual suppressions. The audit is emitted after any rollback, before the
final aggregate verdict; kept candidates may still be deduplicated by the ledger.

These lines are ordinary review logs and require neither a workflow change nor
artifact upload support. Search for `quality-audit` in the Actions Review step.
There is no additional model call or 120-character stream-log truncation. Model
text is escaped as single-line JSON, not interpreted as workflow instructions.
The log intentionally omits raw prompts, context samples and exact evidence
quotes; finding text and verification reasons may nevertheless contain source
snippets. Restrict access and retention as for other internal review logs.
Platform log retention/size limits still apply.

Where artifacts are supported, read `quality.json` for the full audit including
quoted code, and the context/verify stream logs for tool activity.
For an existing installed workflow, add
`${{ runner.temp }}/ai-review/quality.json` to its artifact path list (the new
template already includes it). Do not overwrite local workflow customization.
Switch to `--set quality_mode=enforce` after measuring false positives and retained real defects.
Rollback only the extra stages with `--set quality_mode=off`.

### Remaining issue report

Incremental reviews still inspect new changes and targeted rechecks. Every posted
review, including mention reviews, reports the entire known open issue ledger:
new findings, previous unresolved findings, and previous findings that need
rechecking. Resolved/waived issues do not count as remaining. A new inline
comment is posted only for a new issue. Severity totals and verdicts are derived
from the ledger, not the LLM's chunk summaries. Zero known remaining issues is
not proof of complete coverage.

For each remaining issue, the list keeps its ID, location, status and severity.
The existing PR summary session writes a single Korean sentence explaining the
issue and its impact or the point still to check. This replaces the title in
the list, not the detailed finding. If a sentence is missing, malformed, too
long, or the summary is unavailable, the list uses the original title alone.
It never appends a sliced recheck note or ledger excerpt. Mention and waiver
updates can reuse the last stored sentence without another model call.

The Actions artifact open-issues.json retains the unabridged list of issue
records available at review time (old state markers may already have shortened
descriptions) and counts; mention/open-issues.json is the most recent successful
mention review in that run. A stale ledger referenced by a mention is marked
as needing recheck, rather than asserting earlier issues are confirmed at the
new head. GitHub body length limits may shorten the list, with the omitted count
and artifact reference shown. In an already installed workflow, add
${{ runner.temp }}/ai-review/**/open-issues.json to the artifact path list.

### PR-wide review summary

Chunking is an internal context-size and concurrency mechanism. The review body
presents one PR-level narrative instead of per-chunk excerpts. After quality
verification, issue deduplication, rechecks and the final verdict, a separate
no-exploration, no-resume Claude session synthesizes up to four short Korean
sentences about the reported checks. In the same call it receives the final
issue IDs and available details, recheck notes or historical excerpts to
summarize each remaining issue. The input budget prioritizes issue identities
over optional details and omits whole fields rather than cutting them. The
session also receives bounded review notes and coverage, not the diff.
Its prose is explicitly model-reported; neither the summary nor its failure
can change the verdict, issue counts, coverage or commit gate. The detailed
ledger and existing line comments remain authoritative.

The summary uses `summary_effort` (low by default).
`final_summary_timeout_s` (default 90, range 0–300) limits the additional
session; 0 disables it. It runs only after review, within the remaining review
deadline (with a short publication margin), without taking time from primary
analysis. No extra call is made for an unchanged head, or if no review notes
exist. Invalid, failed or timed-out summaries leave the real review intact
with a short availability notice instead of showing chopped excerpts.

The PR body shows affected files for incomplete coverage, not chunk or tool
execution counts. Up to eight incomplete files and three whole distinct
model-reported limitations are shown; additional entries are counted and
available in `coverage-audit`. Full per-chunk evidence remains in the Actions
step summary, logs and `open-issues.json`. The latter also includes
`final_summary` (status, checks and any accepted issue sentences by ID); its `summary-audit` log row is available
on GHES without artifacts. Compact/report markers carry only the consolidated
previous automatic review evidence; legacy chunk excerpts are not re-rendered
by later mention/waiver updates. CI and DRY_RUN use the same pipeline.

### Developer pre-push review (Claude Code Skill)

Teams can opt in to a project Skill when installing or updating the kit:

```bash
./install.sh --with-local-review-skill /path/to/target-repo
```

Commit the installed kit and `.claude/skills/pre-push-review/SKILL.md` in the
target repository. The default installation does not change `.claude/`; an
existing different Skill is never silently overwritten (compare it against the
template before updating). In a developer's Claude Code session:

```
/pre-push-review origin/main
```

Use the actual PR target ref (e.g. `origin/master`), not the feature branch's
upstream. Fetch the target separately if necessary, commit the intended changes
locally, and run the review before pushing. No automatic fetch, commit, push,
GitHub posting or bot PAT is involved. The Skill runs the **same** CLI, chunk
splitting, large-diff quality policy (shadow/enforce/off), verdict and whole
remaining-issue ledger as CI, in a separate isolated `claude -p` process,
not as an ad hoc review in the interactive conversation. Developers without
Claude Code Skills can run the same entry point directly:

```bash
cd /path/to/target-repo/.github/ai-review
python3 -E -s -B -m review.local --repo ../.. --base origin/main
```

Configure the approved internal endpoint credentials in the developer's shell
(`AI_REVIEW_LLM_BASE_URL` and `AI_REVIEW_LLM_API_KEY`). If neither is set, the
wrapper accepts a complete `ANTHROPIC_BASE_URL` and
`ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` pair from that shell. It does not
read personal settings or attempt public API login. Do not expose credentials
in prompts, commands or committed files. Match the CI model (`AI_REVIEW_MODEL`),
config and any `--set key=value` overrides explicitly. Use `--pr-title` and
`--pr-description` to supply planned PR metadata.

Each execution defaults to a full PR diff review using pinned base and HEAD SHAs.
It requires a clean committed checkout and checks again at completion. After
committing a fix, pass `--previous-run /path/to/ai-review-...` (the earlier
output directory) to reuse the prior ledger and review incrementally. Reuse
requires the same checkout, base SHA, review policy/model/metadata, and an
ancestor HEAD. The server's existing PR state and human waivers are not fetched.
An unchanged/skipped incremental run has no fresh approval; run a full review
if a new verdict is needed.

The wrapper keeps private per-run output directories outside the checkout and
prints a `LOCAL_REVIEW_RESULT` JSON record with the exact reviewed commit,
verdict and artifact location. Read `open-issues.json` for all known remaining
issues and `review.json` for the CI-style review. Artifacts include source and
review logs; keep them internal and remove them when no longer needed.

| Local wrapper exit | Meaning |
|---|---|
| 0 | Fresh `APPROVE`; may still have nonblocking findings |
| 3 | `REQUEST_CHANGES`; fix blockers and rerun |
| 4 | `COMMENT` or no valid fresh result; not approval |
| 1 | Review engine failed |
| 2 | Preflight/configuration error |

Local and server reviews may differ because the model is nondeterministic,
the server's previous state/waivers or PR metadata can differ, and the target
or head may advance. Local review is advisory; CI remains the authoritative
merge check. Avoid changing the checkout or target ref during a run.

## 7. Interfaces

These are useful when wiring the kit into other automation.

**CLI** (run from the kit directory: this repository, or `.github/ai-review/` in a target):
```
python3 -E -s -m review --repo <checkout> --pr <n>                     # online: read state, post
python3 -E -s -m review --dry-run --repo <checkout> --base <sha> --head <sha> \
        [--state-file prev.json] [--out-dir dir]                       # local: post nothing
        [--pr-title title] [--pr-description description]
        [--config extra.json] [--set key=<json> ...]
```
- **Environment, both modes:** `AI_REVIEW_LLM_BASE_URL`, `AI_REVIEW_LLM_API_KEY`, and
  optionally `AI_REVIEW_MODEL`.
- **Environment, online mode only:** `GITHUB_API_URL`, `GITHUB_REPOSITORY`,
  `AI_REVIEW_BOT_PAT` and `AI_REVIEW_BOT_NAME`; optionally `AI_REVIEW_MENTION_SINCE`
  (overrides `mention_since`).
- **Exit codes:**
  - `0`: a review was posted or printed, or the run was skipped because there were no new lines.
  - `1`: one of these failures. A failure comment is posted when possible.
    - reading from GitHub or git failed;
    - posting the review, or dismissing the old change request, failed;
    - the LLM failed for every chunk.
  - `2`: invalid configuration or missing environment.

**Outputs**
- `<out-dir>/review.json`: `{"event", "body", "comments"}`, the exact payload that was posted.
- `<out-dir>/<chunk>/stream.jsonl`: raw Claude stream events.
- `<out-dir>/<chunk>/guard-audit.jsonl`: every guard decision.
- `$GITHUB_STEP_SUMMARY`: a per-chunk table.

**Chunk output** (`config/review-schema.json`, enforced with `--json-schema`):
- `summary`
- `findings[]`, each `{file, line, end_line?, severity, confidence, category, title, detail,
  suggestion?}`
- `previous_findings[]`, each `{id, status: resolved|open|unclear, note?}`
- `incomplete_reason`: a note for people, or `null`. The PR body shows it as `(참고: ...)`; it
  never changes a chunk's status.
- `diff_reviewed`: `true` when the model read the changed lines to the end and judged them. A
  failed build, unread callers, or a spent budget or time are not reasons for `false`. `false`
  makes the chunk `partial`: its findings are kept, its lines stay unreviewed for the next run
  and the review is incomplete (`COMMENT`, or `REQUEST_CHANGES` on a blocking finding). A missing,
  `null` or non-boolean value (possible in plain-text JSON, which has no schema enforcement)
  also makes it `partial`; only an explicit boolean `true` counts as reviewed. The chunk error
  then reads `diff_reviewed missing` (PR cause "diff_reviewed 필드 누락 또는 불리언 아님").

**Korean prose.** The prose fields (`summary`, `title`, `detail`, `suggestion`, `note`,
`incomplete_reason`) must be Korean. The output is judged once as a whole, after removing fenced blocks and inline
code: one Hangul character anywhere counts as Korean, so English identifiers or a stray English
sentence in otherwise Korean text are not re-asked. Output with fewer than 12 ASCII letters in
total (such as `LGTM`) is too short to judge.
After every chunk has finished, a chunk with no Korean at all is re-asked once on
its session (log line `한국어로 다시 받음` or `한국어 재요청 실패 — 원문 유지`). A chunk that gets no
re-ask (`한국어 재요청 생략` in the log) or fails it keeps its output and status. The PR shows
severity and category as Korean labels (`치명`/`중대`/`경미`/`참고`, `버그`, `보안`, ...).

**State marker.** The kit's state lives in an HTML comment inside the bot review body:
```
<!-- ai-review-state {"v": 3, "sha", "complete", "seen", "seen_files", "seen_hunks",
                       "issues", "closed", "recheck_pending"} -->
```
It holds line fingerprints of what was reviewed, plus the issue ledger (state v3): every issue with its
file, a line region that is moved across pushes with `git diff -U0`, status and severity. Closed
issues may be kept in the compact `closed` map (about 20 characters each). Its size is capped at
40,000 characters: over that, seen data becomes whole-file hashes and closed issues go compact,
then the display text of open issues goes (non-blocking first), then the seen data, and only
then the oldest closed records (the body says how many). Open issues are never dropped.
A person other than the bot who dismisses a bot review waives that review's open issues: they
become closed and are not raised again (a different defect next to a closed issue still is).
Do not edit or strip the marker. Spec section 6.2 and
`docs/superpowers/specs/2026-11-02-review-convergence-design.md` define it.

## 8. Verification

1. **Unit and integration tests.** These use a fake `claude` and a fake GitHub, so no network
   is needed. The run takes about 13 minutes.
   ```bash
   python3 -m unittest discover -s tests
   ```
2. **Smoke test on a runner** with the real model:
   ```bash
   examples/buggy-pr/make_repo.sh /tmp/x
   cd <kit> && python3 -E -s -m review --dry-run --repo /tmp/x --base main --head feature
   ```
   It passes when all of the following hold:
   - at least 3 of the 4 planted defects are reported;
   - `review.json` has the event `REQUEST_CHANGES`;
   - every chunk logs `■ done`;
   - no `✖ ... denied` line comes from a real escape attempt.
3. **Runner checklist.** Work through the "Pending verification on the runner" table in
   `docs/runbook.md`. It covers:
   - that a PR's `CLAUDE.md` is not loaded;
   - the guard audit log;
   - `--resume`;
   - fixed prompt tokens;
   - `max_model_len`;
   - that `--agent` replaces the system prompt.

   **None of these has been run yet** on a real runner and model. They need the air-gapped
   runner with LiteLLM/vLLM.

## 9. Notes for AI agents doing the integration

When an AI agent installs this kit or migrates a repository to it, follow sections 4–5 in order:
run `install.sh <target>`, adjust `runs-on` and the `env:` values in the installed workflow,
make sure the three secrets and the repository variable `AI_REVIEW_BOT_NAME` exist, and commit
`.github/ai-review/` plus the workflow in one PR.
Do not hand-copy files instead of running `install.sh`, and do not edit `.github/ai-review/`
in the target; change the kit repository and re-install.

Do not change these invariants; each one is load-bearing for security or for correctness of the
verdict:

1. The `claude` child process gets **no GitHub token**. Keep `persist-credentials: false` on the
   checkout. Only `review/github_api.py` uses `AI_REVIEW_BOT_PAT`.
2. Keep the tool limits in `config/settings.json` and `review/hooks/guard.py` as they are.
   - Tools: `Read`/`Grep`/`Glob` are allowed inside the repository only, and `Bash` only for
     read-only `git` subcommands.
   - Shell metacharacters are denied.
   - Mode stays `dontAsk`, and `CLAUDE_CONFIG_DIR` stays a fresh empty directory.
3. The verdict is computed in `review/aggregate.py`, never by the model. Never let a run that
   did not review everything return `APPROVE`. That covers incomplete, failed or truncated chunks,
   skipped files, and an unconfirmed previous blocker.
4. The state marker format (v3) is shared between runs. Changing it means the next run on every
   open PR does a full review again. Bump `"v"` if you change its meaning.
5. Workflow permissions stay `contents: read`. Posting uses the bot PAT. Keep the plain
   `pull_request` trigger; do not switch to `pull_request_target`, which would run with
   secrets on PRs from forks.
6. Keep `.github/ai-review/**` in `exclude_globs`, so the installed kit is not reviewed.
7. The trust model is deliberate: the PR's own workflow and kit run, so PR authors are trusted
   (section 1). Do not present the bot as a gate that PR authors cannot bypass.
8. Run `python3 -m unittest discover -s tests` after every change. Kit modules are kept to about
   150–180 lines each.

Things that are **not** provided:
- There is no manual "full re-review" trigger.
- An issue missed in an earlier review is not raised again unless its lines change.
- Merging is not gated by the bot alone. Use branch protection with a human approval.

### Review execution evidence and quiet publication

The report now distinguishes the defect verdict (`APPROVE`, `REQUEST_CHANGES`,
`COMMENT`) from execution coverage. `COMPLETE` means the scheduled target
chunks returned usable results and passed execution checks, **not** that all
possible defects were found. `PARTIAL` means some evidence/coverage was missing;
`FAILED` means no usable chunk result; `NO_TARGETS` means no reviewable changes;
`CARRIED_FORWARD` means a same-head waiver settled the prior ledger without a
new model call. An incomplete run cannot approve, but confirmed blocking
findings still request changes. Build/test results are separate.

The runner counts tool-result failures across exploration and conclusion attempts.
Recovery includes successful identical retries and equivalent Read requests
(canonical file and same or covering explicit line range). A different tool or
range can also recover evidence: the agent reports the failed and later
successful tool-use IDs and the fact it verified. The runner checks both IDs
against the actual stream; the semantic relationship remains model-reported,
not independently proven. Unrelated success alone does not clear an error.
The tool guard closes exploration (budget, time or denial limit) without using `continue:false`; max turns and wall-clock deadlines still bound an uncooperative model.
Review prompts include exact local base/head/merge-base SHAs rather than assuming a local branch or checkout HEAD; Git ancestry suffixes like HEAD~1 are accepted, but shell home expansion stays forbidden.
PreToolUse checks explicit repository paths before charging the explore budget
and suggests nearby names for verified missing paths. Post-tool failure hooks
provide recovery guidance and reference IDs; missing-path probes and malformed
inputs are not evidence failures. Unconfirmed valid execution errors, missing tool results,
a stream processing error, or an explicit `essential_context_missing: true`
make the chunk partial (its findings remain eligible but its lines are not
marked seen). Invalid inputs and guard denials are counted separately
and do not alone withhold approval. Model-reported limitations are visible;
a nonessential note alone is not a failure. Read the unabridged coverage and
model summaries in `open-issues.json`, `local-result.json`, and the
`coverage-audit` Actions log line (no artifact service needed). A bounded
model-reported check summary is included in the PR report, separately from the
authoritative issue counts. These are execution indicators, not a correctness proof.

**Low-noise modes** (default: `native`):
- `compact`: one mutable report, no automatic inline threads. Retains a small
  native review receipt with the existing APPROVE/REQUEST_CHANGES/COMMENT and
  hidden ledger for each reviewed head. Recommended first for existing GHES
  installations and merge queues; the existing native review gate remains.
- `report`: one mutable report, no automatic native reviews or inline threads;
  uses a separate commit-status gate. Requires the deployment steps below.

Set `publish_mode=compact` or `publish_mode=report`.
With the updated installed workflow, set repository variable
`AI_REVIEW_PUBLISH_MODE=compact` (or `report`); for manual runs use
`--set publish_mode=compact` (or `report`).
In report mode the bot creates one PR conversation comment and updates it in place on subsequent
pushes; no new inline comments or submitted native reviews are posted by the
automatic review phase. Its hidden ledger persists all known unresolved issues;
older findings retain a bounded excerpt when the marker budget permits. Explicit
bot mentions still use the normal reply and a native COMMENT receipt when they
change the ledger, and refresh the report. Use `@bot /철회 <issue-id>` for a
withdrawal when there is no inline thread. Existing historical comments are
not deleted. A fresh run checks head and base before publishing; a superseded
run must not mark a different head successful.

**Deployment:** native mode stays the default to avoid silently removing an
existing merge gate. Report mode uses a separate commit status,
`ai-review/decision` (pending while running, success only on APPROVE, failure
on COMMENT or REQUEST_CHANGES). Grant the bot PAT commit-status write and PR
comment permissions; configure that exact required status in branch protection
**before** switching, and retain required human/CODEOWNERS approvals, build/test
and security checks. The status is keyed by commit SHA (as GitHub statuses are),
not by PR/base; do not rely on it alone if the same head is used in multiple PRs
against different bases. A base change detected by a new run forces coverage to
be recomputed. This workflow does not publish a decision on synthetic merge-group
SHAs; test and integrate separately before requiring this context in a merge
queue. On switching back to native, the next review imports the report ledger and
recomputes coverage rather than reusing a status approval. Coordinate removing
the required status only once the native gate is restored; historical report
comments may remain visible with their last report-mode result. For a local preview, use
`python3 -m review.local --base origin/main --set publish_mode=report`; this
uses the same coverage and verdict logic without GitHub writes.
