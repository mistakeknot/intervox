#!/usr/bin/env bash
# PreToolUse gate for commits touching declared voice-carrying files.
# Bash 3.2+ compatible (no heredocs inside command/process substitutions, no Bash 4+ syntax).

set -euo pipefail
trap 'exit 0' ERR

# Tier 1 fast-path: read stdin once without spawning external processes and exit
# immediately unless the raw JSON payload can possibly invoke `git ... commit`
# (including JSON \u escapes and quote/backslash-concatenated tokens like g''it).
payload=""
IFS= read -r -d '' payload || true
[[ -n "$payload" ]] || exit 0

case "$payload" in
  *"\\u"*) ;;
  *git*|*"g'"*i*t*|*"g\\"*i*t*|*'g$'*i*t*|*"gi'"*t*|*"gi\\"*t*|*'gi$'*t*)
    case "$payload" in
      *commit*|*"c'"*o*m*m*i*t*|*"c\\"*o*m*m*i*t*|*'c$'*o*m*m*i*t*|*"co'"*m*m*i*t*|*"co\\"*m*m*i*t*|*'co$'*m*m*i*t*|*"com'"*m*i*t*|*"com\\"*m*i*t*|*'com$'*m*i*t*|*"comm'"*i*t*|*"comm\\"*i*t*|*'comm$'*i*t*|*"commi'"*t*|*"commi\\"*t*|*'commi$'*t*) ;;
      *) exit 0 ;;
    esac
    ;;
  *) exit 0 ;;
esac

# Tier 2: extract tool_input.command and cwd in a single jq call (falling back
# to hooks/voice-commit-parse.py only when jq is unavailable).
SCRIPT_DIR=""
command_text=""
cwd=""
if command -v jq >/dev/null 2>&1; then
  jq_filter='if type == "object" then (if (.tool_input | type == "object") and (.tool_input.command | type == "string") then (.tool_input.command | split("\u0000") | join("")) else "" end) + "\u0000" + (if (.cwd | type == "string") then (.cwd | split("\u0000") | join("")) else "" end) + "\u0000" else empty end'
  {
    IFS= read -r -d '' command_text || true
    IFS= read -r -d '' cwd || true
  } < <(printf '%s' "$payload" | jq -j "$jq_filter" 2>/dev/null)
else
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  {
    IFS= read -r -d '' command_text || true
    IFS= read -r -d '' cwd || true
  } < <(printf '%s' "$payload" | python3 "$SCRIPT_DIR/voice-commit-parse.py" --extract-json 2>/dev/null)
fi

[[ -n "$command_text" ]] || exit 0

# Second fast-exit after JSON decoding: catches \u escapes in non-commit
# commands and payloads where "git" or "commit" appeared only in cwd/metadata,
# while still passing quote/escape-split invocations like `g''it commit`.
case "$command_text" in
  *g*i*t*)
    case "$command_text" in
      *c*o*m*m*i*t*) ;;
      *) exit 0 ;;
    esac
    ;;
  *) exit 0 ;;
esac

# Tier 3: resolve real git commit targets via standalone hooks/voice-commit-parse.py.
if [[ -z "$SCRIPT_DIR" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
fi
PARSER="$SCRIPT_DIR/voice-commit-parse.py"

target_dirs=()
git_dirs=()
work_trees=()
while IFS= read -r -d '' t_dir && IFS= read -r -d '' t_gdir && IFS= read -r -d '' t_wtree; do
  target_dirs+=("$t_dir")
  git_dirs+=("$t_gdir")
  work_trees+=("$t_wtree")
done < <(python3 "$PARSER" "$command_text" "$cwd" 2>/dev/null)

[[ ${#target_dirs[@]} -gt 0 ]] || exit 0

PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd -P)}"
VOICEPATHS="$PLUGIN_ROOT/engine/voicepaths.py"
VOICE_CHECK="$PLUGIN_ROOT/scripts/voice-check.sh"

check_target() {
  local target_dir="$1"
  local git_dir="$2"
  local work_tree="$3"
  local root=""
  local git_cmd=(git)

  if [[ -n "$git_dir" ]]; then
    git_cmd+=(--git-dir="$git_dir")
    if [[ -n "$work_tree" ]]; then
      git_cmd+=(--work-tree="$work_tree")
      root="$(cd "$work_tree" 2>/dev/null && pwd -P)" || return 0
    else
      local cfg_wt=""
      cfg_wt="$("${git_cmd[@]}" config --get core.worktree 2>/dev/null || true)"
      if [[ -n "$cfg_wt" ]]; then
        if [[ "$cfg_wt" == /* ]]; then
          root="$(cd "$cfg_wt" 2>/dev/null && pwd -P)" || return 0
        else
          root="$(cd "$git_dir/$cfg_wt" 2>/dev/null && pwd -P)" || return 0
        fi
      elif [[ "$(basename "$git_dir")" == ".git" && -d "$git_dir/.." ]]; then
        root="$(cd "$git_dir/.." 2>/dev/null && pwd -P)" || return 0
      elif [[ -d "$target_dir" ]]; then
        root="$("${git_cmd[@]}" -C "$target_dir" rev-parse --show-toplevel 2>/dev/null || true)"
        [[ -n "$root" ]] || return 0
      else
        return 0
      fi
    fi
  else
    [[ -d "$target_dir" ]] || return 0
    root="$(git -C "$target_dir" rev-parse --show-toplevel 2>/dev/null)" || return 0
    git_cmd=(git -C "$root")
  fi

  local staged=()
  local staged_path=""
  while IFS= read -r staged_path; do
    [[ -n "$staged_path" ]] && staged+=("$root/$staged_path")
  done < <("${git_cmd[@]}" diff --cached --name-only --diff-filter=ACMR 2>/dev/null)
  [[ ${#staged[@]} -gt 0 ]] || return 0

  local matched_output=""
  matched_output="$(python3 "$VOICEPATHS" match "$root" "${staged[@]}" 2>/dev/null)" || return 0
  local matched=()
  local matched_path=""
  while IFS= read -r matched_path; do
    [[ -n "$matched_path" ]] && matched+=("$matched_path")
  done <<<"$matched_output"
  [[ ${#matched[@]} -gt 0 ]] || return 0

  # --require-match because this hook already matched the staged files against
  # .voicepaths: if voice-check now resolves zero of them, the two match passes
  # disagree (root mismatch, mangled list) and the prose was NOT checked — that
  # must block loudly, never read as a clean pass (exit 3, distinct from the
  # style verdict's 2).
  local report=""
  local status=0
  if report="$("$VOICE_CHECK" --gate --require-match --root "$root" "${matched[@]}" 2>&1)"; then
    status=0
  else
    status=$?
  fi

  if [[ $status -eq 3 ]]; then
    printf '%s' "$report" | python3 "$PARSER" --format-block-internal
    exit 0
  fi

  [[ $status -eq 2 ]] || return 0

  printf '%s' "$report" | python3 "$PARSER" --format-block-style
  exit 0
}

idx=0
while [[ $idx -lt ${#target_dirs[@]} ]]; do
  check_target "${target_dirs[$idx]}" "${git_dirs[$idx]}" "${work_trees[$idx]}"
  idx=$((idx + 1))
done

exit 0
