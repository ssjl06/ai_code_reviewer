#!/usr/bin/env bash
# Install (or update) the AI review kit into a target repository.
#   ./install.sh [--force-workflow] [--with-local-review-skill] <target-repo-dir>
# Copies review/, agent/, config/ into <target>/.github/ai-review/ (replacing it) and
# templates/ai-review.yml to <target>/.github/workflows/ai-review.yml if that file does
# not exist yet (or always with --force-workflow). An existing workflow is kept, except
# that a lower timeout-minutes of the `review` job is raised to the template's value; if the kept file
# still differs from the template, a warning is printed. Nothing else in the target is touched.
set -euo pipefail

usage() {
  echo "usage: $0 [--force-workflow] [--with-local-review-skill] <target-repo-dir>" >&2
  exit 2
}

force_workflow=0
with_local_skill=0
target=""
for arg in "$@"; do
  case "$arg" in
    --force-workflow) force_workflow=1 ;;
    --with-local-review-skill) with_local_skill=1 ;;
    -h|--help) usage ;;
    -*) echo "unknown option: $arg" >&2; usage ;;
    *) [[ -z "$target" ]] || usage; target="$arg" ;;
  esac
done
[[ -n "$target" ]] || usage
[[ -d "$target" ]] || { echo "error: not a directory: $target" >&2; exit 1; }

# review_timeout <workflow> [new]: the integer timeout-minutes of the job `review:` (2-space
# indent under `jobs:`); inside that job's block only. Without `new` prints the value (nothing if
# not found); with `new` prints the whole file with that number replacing it (indentation and
# any trailing comment kept). No YAML library: a line-based scan.
review_timeout() {
  awk -v new="${2:-}" '
    { line = $0 }
    line ~ /^jobs:[ \t]*(#.*)?$/ { in_jobs = 1; in_review = 0; out(line); next }
    line !~ /^[ \t]*(#.*)?$/ && line !~ /^[ \t]/ { in_jobs = 0; in_review = 0 }
    in_jobs && line ~ /^  review:[ \t]*(#.*)?$/ { in_review = 1; key_indent = -1; out(line); next }
    in_review && line !~ /^[ \t]*(#.*)?$/ {
      match(line, /^ */)
      if (RLENGTH <= 2) { in_review = 0 }
      else if (key_indent < 0) { key_indent = RLENGTH }
    }
    in_review && !done && line ~ /^ +timeout-minutes:[ \t]*[0-9]+[ \t]*(#.*)?$/ {
      match(line, /^ */)
      if (RLENGTH == key_indent || key_indent < 0) {
        match(line, /timeout-minutes:[ \t]*/)
        head = substr(line, 1, RSTART + RLENGTH - 1)
        rest = substr(line, RSTART + RLENGTH)
        match(rest, /^[0-9]+/)
        cur = substr(rest, 1, RLENGTH)
        done = 1
        if (new == "") { print cur; exit }
        line = head new substr(rest, RLENGTH + 1)
      }
    }
    { out(line) }
    function out(l) { if (new != "") print l }
  ' "$1"
}

kit_src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="$(cd "$target" && pwd)"
[[ "$target" != "$kit_src" ]] || { echo "error: target is the kit repository itself" >&2; exit 1; }
kit_dst="$target/.github/ai-review"
workflow_dst="$target/.github/workflows/ai-review.yml"
skill_src="$kit_src/templates/skills/pre-push-review/SKILL.md"
skill_dst="$target/.claude/skills/pre-push-review/SKILL.md"
if (( with_local_skill )); then
  for dir in "$target/.claude" "$target/.claude/skills" "$target/.claude/skills/pre-push-review"; do
    if [[ -L "$dir" || ( -e "$dir" && ! -d "$dir" ) ]]; then
      echo "error: invalid local skill directory: $dir" >&2
      exit 1
    fi
  done
  if [[ -L "$skill_dst" ]] || { [[ -e "$skill_dst" ]] && ! cmp -s "$skill_src" "$skill_dst"; }; then
    echo "error: existing $skill_dst differs; compare with $skill_src and move it aside before updating" >&2
    exit 1
  fi
fi

version="$(git -C "$kit_src" rev-parse HEAD 2>/dev/null || echo unknown)"
if [[ "$version" != unknown ]] && [[ -n "$(git -C "$kit_src" status --porcelain -- review agent config templates 2>/dev/null)" ]]; then
  version="$version-dirty"
fi

# Build the new copy next to the destination, then swap it in.
mkdir -p "$target/.github"
staging="$(mktemp -d "$target/.github/.ai-review.tmp.XXXXXX")"
trap 'rm -rf "$staging"' EXIT
for d in review agent config; do
  cp -R "$kit_src/$d" "$staging/$d"
done
find "$staging" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$staging" -name '*.pyc' -type f -delete
echo "$version" > "$staging/VERSION"
printf '__pycache__/\n.ai-review-out/\n' > "$staging/.gitignore"
cat > "$staging/README.md" <<README
# AI review kit (installed copy)

This directory is a copy of the AI PR review kit, installed by \`install.sh\`
from the kit repository (version: $version, see \`VERSION\`).
It is run by \`.github/workflows/ai-review.yml\` and excluded from reviews.

Do not edit it by hand: change the kit repository and re-run
\`install.sh <this-repo>\`, then commit the result.
README

rm -rf "$kit_dst"
mv "$staging" "$kit_dst"
trap - EXIT
echo "installed kit $version -> $kit_dst"

if [[ -e "$workflow_dst" && "$force_workflow" -eq 0 ]]; then
  echo "kept existing $workflow_dst (use --force-workflow to overwrite)"
  tpl_timeout="$(review_timeout "$kit_src/templates/ai-review.yml")"
  cur_timeout="$(review_timeout "$workflow_dst")"
  if [[ -z "$cur_timeout" ]]; then
    echo "warning: could not find timeout-minutes in the review job of $workflow_dst;" >&2
    echo "  set timeout-minutes: ${tpl_timeout:-360} on that job by hand (the review can run longer than a lower value)" >&2
  elif [[ -n "$tpl_timeout" ]] && (( cur_timeout < tpl_timeout )); then
    wf_tmp="$(mktemp "$workflow_dst.tmp.XXXXXX")"
    review_timeout "$workflow_dst" "$tpl_timeout" > "$wf_tmp"
    chmod --reference="$workflow_dst" "$wf_tmp" 2>/dev/null || true   # keep the file's mode (GNU)
    mv "$wf_tmp" "$workflow_dst"
    echo "raised timeout-minutes $cur_timeout -> $tpl_timeout in $workflow_dst"
  fi
  if ! cmp -s "$workflow_dst" "$kit_src/templates/ai-review.yml"; then
    echo "warning: $workflow_dst differs from the current template (e.g. draft PRs are now skipped);" >&2
    echo "  compare with: diff $kit_src/templates/ai-review.yml $workflow_dst" >&2
    echo "  or re-run with --force-workflow" >&2
  fi
else
  mkdir -p "$(dirname "$workflow_dst")"
  cp "$kit_src/templates/ai-review.yml" "$workflow_dst"
  echo "wrote $workflow_dst"
fi

if (( with_local_skill )); then
  mkdir -p "$(dirname "$skill_dst")"
  if [[ ! -e "$skill_dst" ]]; then
    cp "$skill_src" "$skill_dst"
  fi
  echo "installed local review skill -> $skill_dst"
  echo "commit .claude/skills/pre-push-review/SKILL.md too; developers can use /pre-push-review <target-ref>"
fi

cat <<NEXT

Next steps:
  1. Set the three secrets (repository or organization level):
       AI_REVIEW_BOT_PAT, AI_REVIEW_LLM_API_KEY, AI_REVIEW_LLM_BASE_URL
     and the repository variable (Settings, Variables; not a secret):
       AI_REVIEW_BOT_NAME = the bot account's login; reviews fail while the variable is empty
  2. Check runs-on and the env values at the top of .github/workflows/ai-review.yml.
  3. Commit and open a pull request:
       cd "$target"
       git add .github/ai-review .github/workflows/ai-review.yml
       git commit -m "ci: install AI review kit $version"
NEXT
