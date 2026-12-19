"""Structural and hygiene tests for intervox:aleph-voice."""

from pathlib import Path
import json
import re

ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = ROOT / "skills"


def test_aleph_voice_skill_contract():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert "./skills/aleph-voice" in plugin["skills"]
    assert "./skills/housecheck" in plugin["skills"]
    av = SKILLS_DIR / "aleph-voice"
    full = (av / "SKILL.md").read_text(encoding="utf-8")
    compact = (av / "SKILL-compact.md").read_text(encoding="utf-8")
    assert len(full.encode("utf-8")) <= 5120
    assert len(compact.encode("utf-8")) <= 2048
    for tok in (
        "resolve-register.sh",
        "voice-check.sh",
        "engine/intervox",
        "clavain:comms-polish",
        "housecheck",
        "Preserve all factual content",
        "ask explicit user approval before writing",
        "8+ consecutive words",
        "nothing to check",
        "Do not edit files unless asked",
        "--corpus <dir> --out <json>",
    ):
        assert tok in full, f"aleph-voice/SKILL.md missing {tok!r}"
    for tok in ("Preserve all factual content", "ask explicit approval before writing", "nothing to check"):
        assert tok in compact, f"aleph-voice/SKILL-compact.md missing {tok!r}"
    for text in (full, compact):
        assert not re.search(r"/(?:home|Users|root)/[A-Za-z0-9._-]+/", text)
    cmd = (ROOT / "commands" / "intervox.md").read_text(encoding="utf-8")
    assert "intervox:aleph-voice" in cmd
    resolver = (ROOT / "scripts" / "resolve-register.sh").read_text(encoding="utf-8")
    assert "/intervox migrate" not in resolver
