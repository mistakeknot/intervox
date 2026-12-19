---
description: Voice engine with a closed loop — routes to intervox:aleph-voice across apply, lint, housecheck, compare, fingerprint, ingest, analyze, optimize, registers
argument-hint: "<apply|lint|housecheck|compare|fingerprint|ingest|analyze|optimize|registers> [args]"
---

# /intervox

Load **`intervox:aleph-voice`** and execute the matching mode from `$ARGUMENTS`:

| Subcommand | Mode in `intervox:aleph-voice` | Notes |
|---|---|---|
| `apply [--register=<r>] <path or text>` | `apply` | Closed-loop rewrite with verification report card |
| `lint <path or text>` | `lint` | Fingerprint-relative 18-feature LLMism/voice report |
| `housecheck [gate] [paths...]` | `housecheck` | Vale GSV + stylometric `.voicepaths` check |
| `compare <path>` | `compare` | Score existing text against the measured baseline |
| `fingerprint` | `corpus fingerprint` | Rebuild stylometric baselines from corpus |
| `ingest <files...>` | `corpus ingest` | Add unmodified writing samples with provenance |
| `analyze` | `corpus analyze` | `voice-analyzer` agent drafts/updates prose profile |
| `optimize` | `corpus optimize` | Token-trim `voice-profile.md` without dropping rules |
| `registers` | — | Run `bash "${CLAUDE_PLUGIN_ROOT}/scripts/resolve-register.sh" --list` |

No subcommand: show this table plus current state — profile availability (`resolve-register.sh --list`), fingerprints (`ls "${XDG_CONFIG_HOME:-$HOME/.config}/intervox/fingerprints/" 2>/dev/null`), and corpus count (`find "${XDG_CONFIG_HOME:-$HOME/.config}/intervox/corpus" -name '*.md' 2>/dev/null | wc -l`).
