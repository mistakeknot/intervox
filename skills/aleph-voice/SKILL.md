---
name: aleph-voice
description: Closed-loop voice engine — rewrite in the user's measured voice (apply), lint LLMisms (lint), run Vale GSV + stylometric gate (housecheck), compare drafts (compare), and manage corpus/fingerprints/profile (ingest, fingerprint, analyze, optimize); supersedes intervox sub-skills.
allowed-tools: Read, Write, Edit, Bash, Agent
---

# Aleph Voice — Closed-Loop Stylometric Voice Engine

Generate, rewrite, and verify prose in the user's measured voice across registers (`team`, `internal`, `external`, `oss`).

> **Scope boundary vs `clavain:comms-polish`:** Use **`intervox:aleph-voice`** for ongoing voice fidelity, register matching, LLMism linting, and Vale GSV house checks. Use **`clavain:comms-polish`** (explicitly opt-in) for high-stakes external communications requiring zero-context blind-read and compression.

Resolve paths once (never hardcode user paths):
- `ENGINE="${CLAUDE_PLUGIN_ROOT}/engine/intervox"`
- `RESOLVER="${CLAUDE_PLUGIN_ROOT}/scripts/resolve-register.sh"`
- `CHECKER="${CLAUDE_PLUGIN_ROOT}/scripts/voice-check.sh"`
- `VOXDIR="${XDG_CONFIG_HOME:-$HOME/.config}/intervox"`

## Mode Selection

| Mode | Purpose | Backing Script / Engine |
|---|---|---|
| **`apply`** (default) | Closed-loop rewrite in target register (≤3 revise rounds) with verification report card | `resolve-register.sh`, `engine/intervox retrieve` + `verify` |
| **`lint`** | Score draft against measured fingerprint (19 LLMism/voice features) | `engine/intervox lint --draft <file> --baseline <json> --format table` |
| **`housecheck`** | Layered Vale GSV + stylometric check over `.voicepaths` (`--gate` exits 2 on failure) | `scripts/voice-check.sh [--gate] --root "$root" "${files[@]}"` |
| **`compare`** | Measured verification JSON (`verify`) + close-read deviation notes | `engine/intervox verify --draft <file> --baseline <json>` |
| **`corpus ingest`** | Add unmodified human writing samples with provenance (`source`, `date`, `register`, `pre_llm`, `ingested`) | Writes `$VOXDIR/corpus/<register>/sample-YYYYMMDD-<slug>.md` |
| **`corpus fingerprint`** | Rebuild stylometric JSON baselines per register + `all.json` | `engine/intervox fingerprint --corpus <dir> --out <json>` |
| **`corpus analyze`** | Launch `voice-analyzer` agent to draft/update `Foundation` + `Register N:` profile | Diff + explicit user approval; write through symlink |
| **`corpus optimize`** | Token-trim `voice-profile.md` (dedup, directives, keep ≥1 quote/section, ≥10% gain) | Show diff + token delta; require user approval |

## Key Mode Rules

- **`apply` (meaning & approval invariants):**
  - **Preserve all factual content:** Never alter meaning, claims, numbers, or technical accuracy while rewriting for voice.
  - **Ask before writing:** Present the draft and verification report card first; **ask explicit user approval before writing to the target file**.
  - Resolve register via `bash "$RESOLVER" "<register>"` or `bash "$RESOLVER" --infer "<path>"` (exit 2 → stop and surface missing profile). Load `$VOXDIR/fingerprints/<register>.json` (fallback `all.json`; if absent, warn prose-only and skip numeric verification).
  - Retrieve ≤4 exemplars via `"$ENGINE" retrieve --corpus "$VOXDIR/corpus/<register>" --query "<query>" --k 4` (fall back to `$VOXDIR/corpus` if the register subdir is empty). Exemplars steer rhythm only — **never copy or lift phrases of 8+ consecutive words verbatim**. Revise up to 3 rounds.
- **`lint` & `compare`:** For `lint`, present the engine's table verbatim; for `compare`, summarize the JSON returned by `verify` alongside close-read notes. Do not re-litigate measured numbers. Note coverage limits: drafts <50 words are skipped; short drafts (<300 words) skip distributional features (11–19).
- **`housecheck`:** Expand dirs via `git ls-files -- <dir>` (default: `git diff --name-only`). **If no files remain, report "nothing to check" and STOP — do NOT invoke `voice-check.sh` with an empty list** (which exits 2 with usage). Filter via `.voicepaths`; in `--gate` mode, preserve exit 2 verbatim. **Do not edit files unless asked**; report each finding with sentence, rule, and suggested rewrite.
- **`corpus` (`ingest`/`fingerprint`/`analyze`/`optimize`):** Keep ingested samples raw (never clean typos; record `source`, `date`, `register`, `pre_llm`, `ingested`). Never mutate `voice-profile.md` silently — show diff and write through symlink on approval, keeping `## Foundation` and `## Register N:` headings intact.

## Legacy Compatibility

Supersedes `intervox:{apply,lint,housecheck,compare,ingest,fingerprint,analyze,optimize}` (kept as transition directories; one-time `intervox:migrate` is retired and kept only as a legacy transition entry).
