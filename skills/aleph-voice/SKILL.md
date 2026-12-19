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
| **`lint`** | Score draft against measured fingerprint (18 LLMism/voice features) | `engine/intervox lint --draft <file> --baseline <json> --format table` |
| **`housecheck`** | Layered Vale GSV + stylometric check over `.voicepaths` (`--gate` exits 2 on failure) | `scripts/voice-check.sh [--gate] --root "$root" "${files[@]}"` |
| **`compare`** | Measured verification score + close-read deviation notes | `engine/intervox verify --draft <file> --baseline <json>` |
| **`corpus ingest`** | Add unmodified human writing samples with provenance (`register`, `date`, `pre_llm`) | Writes `$VOXDIR/corpus/<register>/sample-YYYYMMDD-<slug>.md` |
| **`corpus fingerprint`** | Rebuild stylometric JSON baselines per register + `all.json` | `engine/intervox fingerprint` |
| **`corpus analyze`** | Launch `voice-analyzer` agent to draft/update `Foundation` + `Register N:` profile | Diff + explicit user approval; write through symlink |
| **`corpus optimize`** | Token-trim `voice-profile.md` (dedup, directives, keep ≥1 quote/section, ≥10% gain) | Show diff + token delta; require user approval |

## Key Mode Rules

- **`apply`:** Resolve register via `bash "$RESOLVER" "<register>"` or `bash "$RESOLVER" --infer "<path>"` (exit 2 → stop and surface missing profile). Load `$VOXDIR/fingerprints/<register>.json` (fallback `all.json`; if absent, warn prose-only and skip numeric verification). Retrieve ≤4 exemplars via `"$ENGINE" retrieve --corpus "$VOXDIR/corpus/<register>" --query "<query>" --k 4` (style inspiration only — never quote into output). Draft, lint/verify, revise up to 3 rounds, and present the draft + report card.
- **`lint` & `compare`:** Present the engine's table verbatim; do not re-litigate measured numbers. Note partial coverage on texts <300 words (distributional features 16–18 skipped).
- **`housecheck`:** Expand dirs via `git ls-files -- <dir>` (default: `git diff --name-only`); respect `.voicepaths` filtering. In `--gate` mode, preserve exit 2 verbatim — never soften a failure.
- **`corpus` (`ingest`/`fingerprint`/`analyze`/`optimize`):** Never clean up typos in ingested samples; flag AI-contaminated (`pre_llm: false`) samples. Never mutate `voice-profile.md` silently — always show diff and write through symlink on approval. Preserve `## Foundation` and `## Register N:` headings.

## Legacy Compatibility

Supersedes `intervox:{apply,lint,housecheck,compare,ingest,fingerprint,analyze,optimize}` (and retires one-time `intervox:migrate` and delisted `interfluence:*`).
