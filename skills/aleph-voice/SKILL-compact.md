---
name: aleph-voice
description: Closed-loop voice engine (apply, lint, housecheck, compare, corpus ingest/fingerprint/analyze/optimize); supersedes intervox sub-skills.
---

# Aleph Voice (Compact)

Use for ongoing voice fidelity, LLMism linting, and Vale GSV house checks (`clavain:comms-polish` is separate for opt-in high-stakes external blind-reads).

Paths: `ENGINE="${CLAUDE_PLUGIN_ROOT}/engine/intervox"`, `RESOLVER="${CLAUDE_PLUGIN_ROOT}/scripts/resolve-register.sh"`, `CHECKER="${CLAUDE_PLUGIN_ROOT}/scripts/voice-check.sh"`, `VOXDIR="${XDG_CONFIG_HOME:-$HOME/.config}/intervox"`.

- **`apply`:** **Preserve all factual content and technical accuracy**; resolve register → retrieve ≤4 exemplars (fallback `$VOXDIR/corpus`; never lift 8+ word phrases verbatim) → draft → lint/verify (≤3 rounds) → present draft + report card and **ask explicit approval before writing the file**.
- **`lint` / `compare`:** `engine/intervox lint --format table` or `verify --baseline <json>` (JSON output); keep numbers verbatim (<50w skipped; <300w partial).
- **`housecheck`:** If no files remain, report nothing to check and STOP (do not invoke `voice-check.sh` empty). Otherwise run `voice-check.sh [--gate] --root "$root" "${files[@]}"`; never soften `--gate` exit 2; do not edit files unless asked; report sentence, rule, and rewrite.
- **`corpus` (`ingest|fingerprint|analyze|optimize`):** `fingerprint` requires `--corpus <dir> --out <json>`; record full provenance (`source`, `date`, `register`, `pre_llm`, `ingested`); require approval before editing `voice-profile.md` (write through symlink).

Supersedes `intervox:{apply,lint,housecheck,compare,ingest,fingerprint,analyze,optimize}`.
