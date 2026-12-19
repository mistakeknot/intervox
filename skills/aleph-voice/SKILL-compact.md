---
name: aleph-voice
description: Closed-loop voice engine (apply, lint, housecheck, compare, corpus ingest/fingerprint/analyze/optimize); supersedes intervox sub-skills.
---

# Aleph Voice (Compact)

Use for ongoing voice fidelity, LLMism linting, and Vale GSV house checks (`clavain:comms-polish` is separate for opt-in high-stakes external blind-reads).

Paths: `ENGINE="${CLAUDE_PLUGIN_ROOT}/engine/intervox"`, `RESOLVER="${CLAUDE_PLUGIN_ROOT}/scripts/resolve-register.sh"`, `CHECKER="${CLAUDE_PLUGIN_ROOT}/scripts/voice-check.sh"`, `VOXDIR="${XDG_CONFIG_HOME:-$HOME/.config}/intervox"`.

- **`apply`:** Resolve register (`--infer <path>` or explicit) → retrieve ≤4 exemplars (never quote) → draft → lint/verify (≤3 rounds) → present draft + report card.
- **`lint` / `compare`:** Run `engine/intervox lint --format table` or `verify --baseline <json>`; keep numbers verbatim (note partial coverage <300 words).
- **`housecheck`:** Run `scripts/voice-check.sh [--gate] --root "$root" "${files[@]}"` over `.voicepaths`; never soften `--gate` exit 2.
- **`corpus` (`ingest|fingerprint|analyze|optimize`):** Preserve raw human samples with `pre_llm` provenance; show diff and require approval before editing `voice-profile.md` (write through symlink).

Supersedes `intervox:{apply,lint,housecheck,compare,ingest,fingerprint,analyze,optimize}`.
