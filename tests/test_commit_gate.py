#!/usr/bin/env python3
"""Regression tests for hooks/voice-commit-gate.sh short-circuit and commit detection."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
COMMIT_GATE = ROOT_DIR / "hooks" / "voice-commit-gate.sh"
COMMIT_PARSER = ROOT_DIR / "hooks" / "voice-commit-parse.py"
ENGINE = ROOT_DIR / "engine" / "intervox"
FIXTURES = ROOT_DIR / "tests" / "fixtures"


@pytest.fixture(scope="module")
def gate_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("vg_env")
    config = base / "config"
    declared_repo = base / "declared-repo"
    outside_dir = base / "outside"
    commit_named_dir = base / "commit-workspace"
    (config / "intervox" / "fingerprints").mkdir(parents=True)
    declared_repo.mkdir()
    outside_dir.mkdir()
    commit_named_dir.mkdir()

    subprocess.run(
        [
            sys.executable,
            str(ENGINE),
            "fingerprint",
            "--corpus",
            str(FIXTURES / "corpus"),
            "--out",
            str(config / "intervox" / "fingerprints" / "all.json"),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )

    (declared_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    (declared_repo / "sub").mkdir()
    shutil.copy2(FIXTURES / "sloppy-draft.md", declared_repo / "sloppy.md")
    subprocess.run(["git", "-C", str(declared_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(declared_repo), "add", "sloppy.md"], check=True)

    return {
        "base": base,
        "config": config,
        "declared_repo": declared_repo,
        "outside_dir": outside_dir,
        "commit_named_dir": commit_named_dir,
    }


def _run_gate(
    payload: str,
    config: Path,
    *,
    env_override: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(config)
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [str(COMMIT_GATE)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _make_sentinel_bin(tmp_path: Path, names: tuple[str, ...]) -> tuple[Path, Path]:
    bin_dir = tmp_path / "sentinel-bin"
    bin_dir.mkdir()
    log_file = tmp_path / "invoked.log"
    for name in names:
        stub = bin_dir / name
        stub.write_text(
            f"#!/usr/bin/env bash\necho '{name}' >> '{log_file}'\nexit 99\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir, log_file


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "pytest -q",
        "git status",
        "git diff --cached",
        "git log -n 5 --oneline",
        "git add sloppy.md",
        "echo 'ready to commit'",
        "npm test",
    ],
)
def test_fast_path_skips_jq_python_and_git(
    gate_env: dict[str, Path], tmp_path: Path, command: str
) -> None:
    bin_dir, log_file = _make_sentinel_bin(tmp_path, ("jq", "python3", "git"))
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    result = _run_gate(
        payload,
        gate_env["config"],
        env_override={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert not log_file.exists(), f"fast path unexpectedly spawned: {log_file.read_text()}"


def test_tier2_jq_short_circuits_unicode_non_commit_without_python(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq not installed")
    bin_dir, log_file = _make_sentinel_bin(tmp_path, ("python3", "git"))
    # Raw JSON contains \u escape, so Tier 1 falls through to jq; decoded command
    # is `git status` (no "commit"), so Tier 2 exits before python3/git.
    raw_payload = (
        '{"cwd":'
        + json.dumps(str(gate_env["declared_repo"]))
        + ',"tool_input":{"command":"\\u0067it status"}}'
    )
    result = _run_gate(
        raw_payload,
        gate_env["config"],
        env_override={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert not log_file.exists(), f"Tier 2 unexpectedly spawned: {log_file.read_text()}"


def test_tier2_jq_short_circuits_commit_in_cwd_without_python(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq not installed")
    bin_dir, log_file = _make_sentinel_bin(tmp_path, ("python3", "git"))
    payload = json.dumps(
        {"cwd": str(gate_env["commit_named_dir"]), "tool_input": {"command": "git status"}}
    )
    result = _run_gate(
        payload,
        gate_env["config"],
        env_override={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert not log_file.exists(), f"Tier 2 unexpectedly spawned: {log_file.read_text()}"


@pytest.mark.parametrize(
    "command",
    [
        'echo "git commit -m test"',
        "echo 'git commit -m test'",
        'git log --grep="git commit"',
        "git add commit.md",
        "git commit-tree HEAD^{tree}",
        "git commit-graph write",
        "# git commit -m test",
        "cat <<'EOF'\ngit commit -m test\nEOF",
        "cat <<-'EOF'\n\tgit commit -m test\n\tEOF",
        "command -v git commit",
        "git commit --help",
        "git commit -h",
    ],
)
def test_non_commit_commands_mentioning_git_and_commit_do_not_block(
    gate_env: dict[str, Path], command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    result = _run_gate(payload, gate_env["config"])
    assert result.returncode == 0
    assert result.stdout == "", f"unexpected block for {command!r}: {result.stdout}"


def _assert_blocks(result: subprocess.CompletedProcess[str], label: str) -> None:
    assert result.returncode == 0, f"{label}: rc={result.returncode}, stderr={result.stderr}"
    assert result.stdout.strip(), f"{label}: expected block decision, got empty stdout"
    data = json.loads(result.stdout)
    assert data["decision"] == "block", data
    assert "HOUSE-STYLE GATE:" in data["reason"], data


def test_real_git_commit_variants_trigger_full_gate(gate_env: dict[str, Path]) -> None:
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])
    git_bin = shutil.which("git") or "/usr/bin/git"

    cases: list[tuple[str, str, str]] = [
        ("plain", repo, "git commit -F /tmp/message"),
        ("git -C from outside", outside, f"git -C {repo} commit -m 'update'"),
        ("git -C attached from outside", outside, f"git -C{repo} commit -m 'update'"),
        ("git --git-dir from outside", outside, f"git --git-dir={repo}/.git commit -m 'update'"),
        (
            "git --git-dir --work-tree from outside",
            outside,
            f"git --git-dir {repo}/.git --work-tree {repo} commit -m 'update'",
        ),
        ("GIT_DIR env prefix from outside", outside, f"GIT_DIR={repo}/.git git commit -m 'update'"),
        ("cd && git commit from outside", outside, f"cd {repo} && git commit -m 'update'"),
        ("chained ||", repo, "false || git commit -m 'update'"),
        ("chained ;", repo, "echo ok; git commit -m 'update'"),
        ("piped |", repo, "echo 'msg' | git commit -F -"),
        ("env prefix", repo, 'FOO=bar BAZ="a b" git commit -m "update"'),
        (
            "env wrapper + global git opts",
            repo,
            "env FOO=bar git -c user.name=Test --no-pager commit -m 'update'",
        ),
        ("command wrapper", repo, "command git commit -m 'update'"),
        ("absolute git path", repo, f"{git_bin} commit -m 'update'"),
        ("shell keyword then", repo, "if true; then git commit -m 'update'; fi"),
        (
            "VOICEGATE=skip inside commit message does not bypass",
            repo,
            'git commit -m "document VOICEGATE=skip usage"',
        ),
        ("commit after heredoc", repo, "cat <<'EOF'\nhello\nEOF\ngit commit -m 'after'"),
        ("command substitution", repo, 'out="$(git commit -m hi)"'),
        ("commit with -m --help is not help-only", repo, 'git commit -m "--help"'),
        ("newline-separated cd then git commit", outside, f"cd {repo}\ngit commit -m 'update'"),
    ]

    for label, cwd, command in cases:
        payload = json.dumps({"cwd": cwd, "tool_input": {"command": command}})
        result = _run_gate(payload, gate_env["config"])
        _assert_blocks(result, label)


def test_git_commit_with_spaces_in_repo_path_and_clean_commit_passes(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    spaced_repo = tmp_path / "repo with spaces"
    spaced_repo.mkdir()
    (spaced_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "sloppy-draft.md", spaced_repo / "sloppy.md")
    subprocess.run(["git", "-C", str(spaced_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(spaced_repo), "add", "sloppy.md"], check=True)

    payload = json.dumps(
        {
            "cwd": str(gate_env["outside_dir"]),
            "tool_input": {"command": f'git -C "{spaced_repo}" commit -m "update"'},
        }
    )
    _assert_blocks(_run_gate(payload, gate_env["config"]), "git -C repo with spaces")

    # Clean draft in declared repo must pass silently (exit 0, empty stdout)
    clean_repo = tmp_path / "clean-repo"
    clean_repo.mkdir()
    (clean_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "clean-draft.md", clean_repo / "clean.md")
    subprocess.run(["git", "-C", str(clean_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(clean_repo), "add", "clean.md"], check=True)

    clean_payload = json.dumps(
        {"cwd": str(clean_repo), "tool_input": {"command": "git commit -m 'clean'"}}
    )
    clean_res = _run_gate(clean_payload, gate_env["config"])
    assert clean_res.returncode == 0
    assert clean_res.stdout == ""


def test_json_unicode_escape_git_commit_triggers_gate(gate_env: dict[str, Path]) -> None:
    repo_json = json.dumps(str(gate_env["declared_repo"]))
    for label, raw_cmd in [
        ("escaped git", r"\u0067it commit -m hi"),
        ("escaped commit", r"git \u0063ommit -m hi"),
        ("escaped git -C from outside", rf"\u0067it -C {gate_env['declared_repo']} commit -m hi"),
    ]:
        cwd_json = (
            json.dumps(str(gate_env["outside_dir"])) if "outside" in label else repo_json
        )
        raw_payload = f'{{"cwd":{cwd_json},"tool_input":{{"command":"{raw_cmd}"}}}}'
        result = _run_gate(raw_payload, gate_env["config"])
        _assert_blocks(result, label)


def test_python_fallback_when_jq_absent(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    # Build a PATH directory containing symlinks to bash/cat/git/python3/env/dirname/basename
    # but explicitly omitting jq.
    no_jq_bin = tmp_path / "no-jq-bin"
    no_jq_bin.mkdir()
    for tool in ("bash", "cat", "git", "python3", "env", "dirname", "basename", "grep", "sed", "awk", "mktemp", "rm"):
        found = shutil.which(tool)
        if found:
            (no_jq_bin / tool).symlink_to(found)

    raw_payload = (
        '{"cwd":'
        + json.dumps(str(gate_env["declared_repo"]))
        + ',"tool_input":{"command":"\\u0067it commit -m hi"}}'
    )
    result = _run_gate(
        raw_payload,
        gate_env["config"],
        env_override={"PATH": str(no_jq_bin)},
    )
    _assert_blocks(result, "python fallback without jq")


@pytest.mark.parametrize(
    "command",
    [
        "VOICEGATE=skip git commit -F /tmp/message",
        "env VOICEGATE=skip git commit -m 'update'",
        "export VOICEGATE=skip && git commit -m 'update'",
    ],
)
def test_voicegate_skip_variants_bypass_gate(
    gate_env: dict[str, Path], command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    result = _run_gate(payload, gate_env["config"])
    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.parametrize(
    "raw_payload",
    [
        "",
        "{not-json",
        "{not-json git commit",
        '{"tool_input":{"command":123}}',
        '{"cwd":null,"tool_input":null}',
    ],
)
def test_malformed_and_empty_payloads_fail_open_silently(
    gate_env: dict[str, Path], raw_payload: str
) -> None:
    result = _run_gate(raw_payload, gate_env["config"])
    assert result.returncode == 0
    assert result.stdout == ""


def test_p1_2_bash_32_compatibility_and_standalone_parser() -> None:
    """P1 #2: Python parser lives in hooks/voice-commit-parse.py; hook is Bash 3.2 safe."""
    import re

    assert COMMIT_PARSER.is_file(), "hooks/voice-commit-parse.py must exist"
    py_compile = subprocess.run(
        [sys.executable, "-m", "py_compile", str(COMMIT_PARSER)],
        capture_output=True,
        text=True,
    )
    assert py_compile.returncode == 0, py_compile.stderr

    bash_n = subprocess.run(["bash", "-n", str(COMMIT_GATE)], capture_output=True, text=True)
    assert bash_n.returncode == 0, bash_n.stderr

    if shutil.which("shellcheck"):
        sc = subprocess.run(["shellcheck", str(COMMIT_GATE)], capture_output=True, text=True)
        assert sc.returncode == 0, sc.stdout + sc.stderr

    src = COMMIT_GATE.read_text(encoding="utf-8")
    # Zero embedded Python heredocs or Bash 4+ constructs in voice-commit-gate.sh
    assert "<<'PY'" not in src and '<<"PY"' not in src and "<<PY" not in src
    for forbidden_pat, desc in [
        (r"\bdeclare\s+-[a-zA-Z]*[An]", "declare -A/-n"),
        (r"\b(?:mapfile|readarray)\b", "mapfile/readarray"),
        (r"\$\{[^}]*(?:,,|\^\^|@Q)\}", "Bash 4+ parameter expansion"),
        (r"&>>|\|&", "Bash 4+ redirection"),
        (r"\bcoproc\b", "coproc"),
        (r"\$\{![^}]+\[@\]\}", "indirect array keys expansion"),
    ]:
        assert not re.search(forbidden_pat, src), f"Found non-Bash-3.2 construct ({desc})"

    # Ensure no heredoc operator sits inside a <(...) or $(...) process/command substitution
    for line in src.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "<(" in stripped or "$(" in stripped:
            assert "<<" not in stripped, f"Heredoc inside substitution breaks Bash 3.2: {line!r}"


@pytest.mark.parametrize(
    "label,command",
    [
        ("nested $(dirname) in quotes", 'ROOT="$(cd "$(dirname "$0")" && pwd)"; git add . && git commit -m x'),
        ("nested $(pwd) in quotes", 'V="$(cat "$(pwd)/VERSION")" && git commit -m "v$V"'),
        (
            "heredoc with apostrophe inside $()",
            "MSG=\"$(cat <<'EOF'\nit's broken\nEOF\n)\"; git commit -m \"$MSG\"",
        ),
        ("deeply nested quoted $()", 'X="$(echo "$(echo "it\'s \\"ok\\"")")"; git commit -m "$X"'),
        ("case inside $()", 'X="$(case "$a" in foo|bar) echo 1 ;; *) echo 2 ;; esac)"; git commit -m "$X"'),
        ("comment with ) inside $()", 'X="$(echo hi # ignore ) and "\n)"; git commit -m "$X"'),
    ],
)
def test_p1_3_nested_command_substitutions_never_swallow_commit(
    gate_env: dict[str, Path], label: str, command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), label)


def test_p1_3_non_commit_heredoc_inside_cmd_subst_does_not_block(
    gate_env: dict[str, Path],
) -> None:
    cmd = "MSG=\"$(cat <<'EOF'\nit's a fake git commit -m x\nEOF\n)\""
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": cmd}})
    res = _run_gate(payload, gate_env["config"])
    assert res.returncode == 0
    assert res.stdout == ""


@pytest.mark.parametrize(
    "label,command",
    [
        ("bash -c", 'bash -c "git add . && git commit -m x"'),
        ("bash -lc", "bash -lc 'echo ok; git commit -m x'"),
        ("sh -c", 'sh -c "git commit -m x"'),
        ("zsh -c", "zsh -c 'git commit -m x'"),
        ("dash -c", "dash -c 'git commit -m x'"),
        ("ksh -c", "ksh -c 'git commit -m x'"),
        ("bash -euo pipefail -c", "bash -euo pipefail -c 'git commit -m x'"),
        ("eval string", 'eval "git add . && git commit -m x"'),
        ("eval bare words", "eval git commit -m x"),
        ("bash <<EOF", "bash <<EOF\ngit add . && git commit -m x\nEOF"),
        ("bash <<'EOF'", "bash <<'EOF'\ngit add . && git commit -m x\nEOF"),
        ("sh <<-EOF", "sh <<-EOF\n\tgit commit -m x\n\tEOF"),
        ("bash here-string", 'bash <<< "git commit -m x"'),
        ("cat <<EOF | bash", "cat <<EOF | bash\ngit commit -m x\nEOF"),
    ],
)
def test_p2_4_shell_wrappers_and_eval_catch_commit(
    gate_env: dict[str, Path], label: str, command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), label)


@pytest.mark.parametrize(
    "command",
    [
        'bash -n -c "git commit -m x"',
        'bash -c "echo \'git commit -m x\'"',
        'eval "echo \'git commit -m x\'"',
    ],
)
def test_p2_4_non_commit_shell_wrappers_do_not_block(
    gate_env: dict[str, Path], command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    res = _run_gate(payload, gate_env["config"])
    assert res.returncode == 0
    assert res.stdout == ""


def test_p2_5_cd_dash_and_failed_or_conditional_cd_tracking(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])

    for label, cwd, cmd, env_extra in [
        ("cd outside && cd - && git commit", repo, f"cd {outside} && cd - && git commit -m x", None),
        ("cd - using OLDPWD env", outside, "cd - && git commit -m x", {"OLDPWD": repo}),
        ("failed cd || true", repo, "cd /nonexist-mk-f313 || true; git commit -m x", None),
        (
            "cd sub 2>/dev/null; failed cd || true",
            repo,
            "cd sub 2>/dev/null; cd /nonexist-mk-f313 || true; git commit -m x",
            None,
        ),
        ("failed cd ; git commit", repo, "cd /nonexist-mk-f313; git commit -m x", None),
        ("failed cd && echo ok; git commit", repo, "cd /nonexist-mk-f313 && echo ok; git commit -m x", None),
        ("conditional if cd outside", repo, f"if cd {outside}; then echo ok; fi; git commit -m x", None),
    ]:
        payload = json.dumps({"cwd": cwd, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"], env_override=env_extra), label)

    # Control: valid unconditional `cd <clean_repo> && git commit` from dirty repo must NOT block
    clean_repo = tmp_path / "clean-cd-target"
    clean_repo.mkdir()
    (clean_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "clean-draft.md", clean_repo / "clean.md")
    subprocess.run(["git", "-C", str(clean_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(clean_repo), "add", "clean.md"], check=True)

    for cmd in (
        f"cd {clean_repo} && git commit -m 'clean'",
        f"cd {clean_repo}\ngit commit -m 'clean'",
    ):
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        res = _run_gate(payload, gate_env["config"])
        assert res.returncode == 0
        assert res.stdout == "", f"unexpected block for clean cd target {cmd!r}: {res.stdout}"


@pytest.mark.parametrize(
    "label,command",
    [
        ("&& backslash-newline", "git add . && \\\n  git commit -m x"),
        ("git backslash-newline commit", "git \\\n commit -m x"),
        ("mid-word backslash-newline", "g\\\nit com\\\nmit -m x"),
        ("CRLF backslash-newline", "git add . && \\\r\n  git commit -m x"),
        ("comment does not continue across newline", "# comment \\\ngit commit -m x"),
    ],
)
def test_p2_6_line_continuation_catches_commit(
    gate_env: dict[str, Path], label: str, command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), label)


def test_p2_6_line_continuation_inside_single_quotes_ignored(gate_env: dict[str, Path]) -> None:
    cmd = "echo 'git \\\n commit -m x'"
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": cmd}})
    res = _run_gate(payload, gate_env["config"])
    assert res.returncode == 0
    assert res.stdout == ""


@pytest.mark.parametrize(
    "label,command",
    [
        ("git commit -am -h", "git commit -am -h"),
        ("git commit -am --help", "git commit -am --help"),
        ("git commit -m -h", "git commit -m -h"),
        ("git commit -am-h", "git commit -am-h"),
        ("git commit -F -h", "git commit -F -h"),
        ("git commit -C -h", "git commit -C -h"),
        ("git commit -c -h", "git commit -c -h"),
        ("git commit --author -h", "git commit --author -h"),
        ("git commit --date --help", "git commit --date --help"),
        ("git commit -- -h", "git commit -- -h"),
        ("((x = 1 << 2)) multiline", "((x = 1 << 2))\ngit commit -m x"),
        ("x=$((1 << 2)) multiline", "x=$((1 << 2))\ngit commit -m x"),
        ('quoted "$((1 << 2))" multiline', 'echo "$((1 << 2))"\ngit commit -m x'),
        ("if (( 1 << 2 )); then", "if (( 1 << 2 )); then\ngit commit -m x\nfi"),
    ],
)
def test_p3_9_commit_opt_args_and_arithmetic_shifts(
    gate_env: dict[str, Path], label: str, command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), label)


@pytest.mark.parametrize(
    "command",
    [
        "git commit -ah",
        "git commit -am 'msg' --help",
        "git commit -u -h",
    ],
)
def test_p3_9_real_commit_help_flags_do_not_block(
    gate_env: dict[str, Path], command: str
) -> None:
    payload = json.dumps({"cwd": str(gate_env["declared_repo"]), "tool_input": {"command": command}})
    res = _run_gate(payload, gate_env["config"])
    assert res.returncode == 0
    assert res.stdout == ""


def test_p3_10_extra_wrappers_and_quoted_git_concatenation(gate_env: dict[str, Path]) -> None:
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])

    for label, cwd, cmd in [
        ("sudo", repo, "sudo git commit -m x"),
        ("sudo -u -E", repo, "sudo -u root -E git commit -m x"),
        ("sudo -D outside", outside, f"sudo -D {repo} git commit -m x"),
        ("stdbuf -oL", repo, "stdbuf -oL git commit -m x"),
        ("stdbuf -i0 -oL -eL", repo, "stdbuf -i0 -oL -eL git commit -m x"),
        ("env -S", repo, "env -S 'FOO=1 git commit -m x'"),
        ("env --split-string GIT_DIR", outside, f'env --split-string="GIT_DIR={repo}/.git git commit -m x"'),
        ("env -S bash -c", repo, 'env -S "bash -c \'git commit -m x\'"'),
        ("g''it commit", repo, "g''it commit -m x"),
        ('g""it commit', repo, 'g""it commit -m x'),
        (r"g\it commit", repo, r"g\it commit -m x"),
        ("g$''it commit", repo, "g$''it commit -m x"),
        ("git c''ommit", repo, "git c''ommit -m x"),
        ('g\'\'it c""ommit', repo, 'g\'\'it c""ommit -m x'),
        ("chained wrappers + g''it", repo, "sudo env -S \"FOO=1 stdbuf -oL g''it commit -m x\""),
    ]:
        payload = json.dumps({"cwd": cwd, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"]), label)

    # VOICEGATE=skip inside env -S must still bypass
    skip_payload = json.dumps(
        {"cwd": repo, "tool_input": {"command": "env -S 'VOICEGATE=skip git commit -m x'"}}
    )
    skip_res = _run_gate(skip_payload, gate_env["config"])
    assert skip_res.returncode == 0
    assert skip_res.stdout == ""


def test_r3_p2_1_conditional_and_non_parent_mutating_cd_never_hides_commit(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    """R3 P2-1: conditional and non-parent-mutating `cd` scopes never drop start_dir."""
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])

    for label, cwd, cmd in [
        # Exact 7 R2 bypasses
        ("false && cd", repo, f"false && cd {outside}; git commit -m x"),
        ("true || cd", repo, f"true || cd {outside}; git commit -m x"),
        ("if false; then cd", repo, f"if false; then cd {outside}; fi; git commit -m x"),
        ("f(){ cd; } function def", repo, f"f(){{ cd {outside}; }}; git commit -m x"),
        ("background cd &", repo, f"cd {outside} & git commit -m x"),
        ("pipeline cd | cat", repo, f"cd {outside} | cat; git commit -m x"),
        ("[ -d /nonexist ] && cd", repo, f"[ -d /nonexist ] && cd {outside}; git commit -m x"),
        # Additional conditional & non-parent-mutating scopes
        ("pipeline echo | cd", repo, f"echo x | cd {outside}; git commit -m x"),
        ("pipeline cd |& cat", repo, f"cd {outside} |& cat; git commit -m x"),
        ("function keyword def", repo, f"function f {{ cd {outside}; }}; git commit -m x"),
        ("function keyword with parens", repo, f"function f() {{ cd {outside}; }}; git commit -m x"),
        ("multiline function def", repo, f"f()\n{{\n  cd {outside}\n}}\ngit commit -m x"),
        ("subshell (cd)", repo, f"(cd {outside}); git commit -m x"),
        ("for loop cd", repo, f"for x in; do cd {outside}; done; git commit -m x"),
        ("while false cd", repo, f"while false; do cd {outside}; done; git commit -m x"),
        ("until true cd", repo, f"until true; do cd {outside}; done; git commit -m x"),
        ("case arm cd", repo, f"case x in y) cd {outside} ;; esac; git commit -m x"),
        ("else branch cd", repo, f"if true; then echo ok; else cd {outside}; fi; git commit -m x"),
        ("true || cd && commit", repo, f"true || cd {outside} && git commit -m x"),
        ("false && newline cd", repo, f"false &&\n  cd {outside}\ngit commit -m x"),
        ("piped brace group cd", repo, f"{{ cd {outside}; }} | cat; git commit -m x"),
        ("background brace group cd", repo, f"{{ cd {outside}; }} & git commit -m x"),
        ("conditional brace group cd", repo, f"false && {{ cd {outside}; }}; git commit -m x"),
        ("subshell && cd", repo, f"(false) && cd {outside}; git commit -m x"),
        ("arith && cd", repo, f"(( 0 )) && cd {outside}; git commit -m x"),
        ("coproc cd", repo, f"coproc cd {outside}; git commit -m x"),
        ("commit inside function body", repo, "f() { git commit -m x; }; f"),
        ("subshell cd to dirty repo", outside, f"(cd {repo} && git commit -m x)"),
    ]:
        payload = json.dumps({"cwd": cwd, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"]), label)

    # Control: `(cd $C && git commit -m x)` evaluates commit inside clean repo $C
    clean_repo = tmp_path / "clean-subshell-repo"
    clean_repo.mkdir()
    (clean_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "clean-draft.md", clean_repo / "clean.md")
    subprocess.run(["git", "-C", str(clean_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(clean_repo), "add", "clean.md"], check=True)

    sub_payload = json.dumps(
        {"cwd": repo, "tool_input": {"command": f"(cd {clean_repo} && git commit -m x)"}}
    )
    sub_res = _run_gate(sub_payload, gate_env["config"])
    assert sub_res.returncode == 0
    assert sub_res.stdout == "", f"unexpected block for clean subshell commit: {sub_res.stdout}"


def test_r3_p2_2_unconditional_multiline_cd_to_clean_repo_does_not_false_block(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    """R3 P2-2: unconditional `cd $C && ...` and `cd $C || exit 1` do not false-block."""
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])
    clean_repo = tmp_path / "clean-multiline-repo"
    clean_repo.mkdir()
    (clean_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "clean-draft.md", clean_repo / "clean.md")
    subprocess.run(["git", "-C", str(clean_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(clean_repo), "add", "clean.md"], check=True)

    for label, cmd in [
        # Exact 3 R2 false-blocks
        ("cd && git add multiline", f"cd {clean_repo} && git add -A\ngit commit -m x"),
        ("cd || exit 1 multiline", f"cd {clean_repo} || exit 1\ngit commit -m x"),
        ("cd && npm test multiline", f"cd {clean_repo} && npm test\ngit add -A\ngit commit -m x"),
        # Related clean idioms
        ("cd || return 1 multiline", f"cd {clean_repo} || return 1\ngit commit -m x"),
        ("cd || brace exit multiline", f"cd {clean_repo} || {{ echo fail >&2; exit 1; }}\ngit commit -m x"),
    ]:
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        res = _run_gate(payload, gate_env["config"])
        assert res.returncode == 0
        assert res.stdout == "", f"{label}: unexpected block: {res.stdout}"

    # R1 P2 #5 and non-terminating `||` protections must STILL block
    for label, cmd in [
        ("cd outside && cd -", f"cd {outside} && cd - && git commit -m x"),
        ("cd /nonexist || true", "cd /nonexist-mk-f313 || true; git commit -m x"),
        ("cd /nonexist 2>/dev/null", "cd /nonexist-mk-f313 2>/dev/null; git commit -m x"),
        ("if cd /nonexist", "if cd /nonexist-mk-f313; then true; fi; git commit -m x"),
        ("cd || subshell exit", f"cd {clean_repo} || (exit 1); git commit -m x"),
        ("cd || background exit", f"cd {clean_repo} || exit 1 & git commit -m x"),
    ]:
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"]), label)


def test_r3_p3_1_commit_signing_key_S_not_misread_as_help(gate_env: dict[str, Path]) -> None:
    """R3 P3-1: `-S<keyid>` consumes remainder of token so `h` in keyid is not `-h`."""
    repo = str(gate_env["declared_repo"])

    for label, cmd in [
        ("-Shannah@example.com", "git commit -Shannah@example.com -m x"),
        ("-aShannah", "git commit -aShannah -m x"),
        ("-S -m -h", "git commit -S -m -h"),
        ("-uh attached untracked mode", "git commit -uh -m x"),
    ]:
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"]), label)

    for cmd in (
        "git commit -S -h",
        "git commit -aS -h",
        "git commit -S --help",
        "git commit -u -h",
    ):
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        res = _run_gate(payload, gate_env["config"])
        assert res.returncode == 0
        assert res.stdout == "", f"unexpected block for help control {cmd!r}: {res.stdout}"


def test_r3_p3_2_top_level_git_help_and_version_do_not_block(gate_env: dict[str, Path]) -> None:
    """R3 P3-2: top-level `git --help/--version/-h/-v commit` never runs commit."""
    repo = str(gate_env["declared_repo"])

    for cmd in (
        "git --help commit",
        "git --version commit",
        "git -h commit",
        "git -v commit",
        f"git -C {repo} --help commit",
        "git --no-pager --version commit",
        "git --exec-path commit",
    ):
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        res = _run_gate(payload, gate_env["config"])
        assert res.returncode == 0
        assert res.stdout == "", f"unexpected block for {cmd!r}: {res.stdout}"

    # Control: `--exec-path=<dir>` DOES execute the subcommand and must still block
    payload = json.dumps(
        {"cwd": repo, "tool_input": {"command": "git --exec-path=/usr/lib/git-core commit -m x"}}
    )
    _assert_blocks(_run_gate(payload, gate_env["config"]), "--exec-path=DIR commit")


def test_r3_p3_3_repeated_unclosed_arith_parses_in_linear_time(
    gate_env: dict[str, Path],
) -> None:
    """R3 P3-3: 50x repeated unclosed `$((` / `((` / `$(` completes in < 100 ms."""
    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location("voice_commit_parse_r3", str(COMMIT_PARSER))
    assert spec is not None and spec.loader is not None
    vcp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vcp)

    repo = str(gate_env["declared_repo"])
    for label, cmd in [
        ("50x unclosed $((", "$(( " * 50),
        ("50x unclosed $(( + commit", "$(( " * 50 + " git commit -m x"),
        ("50x $(( + 50x single )", "$(( " * 50 + " ) " * 50),
        ("50x unclosed (( + ))", "(( " * 50 + " ))"),
        ("50x unclosed $(", "$( " * 50),
    ]:
        t0 = time.perf_counter()
        vcp.extract_targets(cmd, repo)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 100.0, f"{label} took {elapsed_ms:.1f} ms (>= 100 ms)"

    # Valid deeply nested arithmetic followed by commit must stay fast AND block
    nested_valid = "echo " + "$(( " * 50 + "1" + " ))" * 50 + "; git commit -m x"
    t0 = time.perf_counter()
    targets = vcp.extract_targets(nested_valid, repo)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 100.0, f"50x valid nested $(( took {elapsed_ms:.1f} ms"
    assert (repo, "", "") in targets
    payload = json.dumps({"cwd": repo, "tool_input": {"command": nested_valid}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), "50x valid nested $(( + commit")


def test_r3_p3_5_dir_state_cap_preserves_start_dir_and_nul_byte_fail_safe(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    """R3 P3-5: MAX_DIR_STATES never evicts start_dir; NUL bytes never bypass or crash."""
    import importlib.util

    repo = str(gate_env["declared_repo"])

    # 25 chained failed `cd /nopeN || true` must keep start_dir
    chained_nonexist = "; ".join(f"cd /nope-mk-f313-{i} || true" for i in range(25)) + "; git commit -m x"
    payload = json.dumps({"cwd": repo, "tool_input": {"command": chained_nonexist}})
    _assert_blocks(_run_gate(payload, gate_env["config"]), "25x cd /nopeN || true")

    # 25 chained conditional `false && cd <existing_dir>` must also never evict start_dir
    dirs = []
    for i in range(25):
        d = tmp_path / f"dir_{i}"
        d.mkdir()
        dirs.append(str(d))
    chained_existing = "; ".join(f"false && cd {d}" for d in dirs) + "; git commit -m x"
    payload2 = json.dumps({"cwd": repo, "tool_input": {"command": chained_existing}})
    _assert_blocks(_run_gate(payload2, gate_env["config"]), "25x false && cd <existing>")

    # NUL byte in command must sanitize cleanly and still block (both jq & python fallback)
    no_jq_bin = tmp_path / "no-jq-nul"
    no_jq_bin.mkdir()
    for tool in ("bash", "cat", "git", "python3", "env", "dirname", "basename", "grep", "sed", "awk", "mktemp", "rm"):
        found = shutil.which(tool)
        if found:
            (no_jq_bin / tool).symlink_to(found)

    for label, cmd in [
        ("NUL before commit", "echo a\x00b; git commit -m x"),
        ("NUL inside commit message", "git commit -m 'a\x00b'"),
        ("NUL inside git word", "g\x00it commit -m x"),
        ("NUL inside cd path", "cd /tmp/a\x00b; git commit -m x"),
    ]:
        nul_payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(nul_payload, gate_env["config"]), f"jq: {label}")
        _assert_blocks(
            _run_gate(nul_payload, gate_env["config"], env_override={"PATH": str(no_jq_bin)}),
            f"python fallback: {label}",
        )

    # Direct Python API must not raise ValueError on embedded NUL bytes
    spec = importlib.util.spec_from_file_location("voice_commit_parse_nul", str(COMMIT_PARSER))
    assert spec is not None and spec.loader is not None
    vcp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vcp)
    assert (repo, "", "") in vcp.extract_targets("echo a\x00b; git commit -m x", repo)
    assert (repo, "", "") in vcp.extract_targets("cd /tmp/a\x00b; git commit -m x", repo)


def test_r4_newline_operator_termination_closes_n1_n2_and_brace_exit(
    gate_env: dict[str, Path], tmp_path: Path
) -> None:
    """R4 N1/N2/P3-2: newline after a command ends &&/||/| chains (and inside || { ... })."""
    repo = str(gate_env["declared_repo"])
    outside = str(gate_env["outside_dir"])
    clean_repo = tmp_path / "clean-r4-repo"
    clean_repo.mkdir()
    (clean_repo / ".voicepaths").write_text("*.md\n", encoding="utf-8")
    shutil.copy2(FIXTURES / "clean-draft.md", clean_repo / "clean.md")
    subprocess.run(["git", "-C", str(clean_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(clean_repo), "add", "clean.md"], check=True)

    # N1 (P2): newline-terminated &&/|| chains must restore prior_states and BLOCK
    for label, cmd in [
        ("N1: cd /nonexist && git add -A + nl + commit", "cd /nonexist-mk-f313 && git add -A\ngit commit -m x"),
        ("N1: [ -d /nonexist ] && cd $O && npm test + nl + commit", f"[ -d /nonexist-mk-f313 ] && cd {outside} && npm test\ngit commit -m x"),
        ("N1: false && cd $O + nl + commit", f"false && cd {outside}\ngit commit -m x"),
        ("N1: true || cd $O + nl + commit", f"true || cd {outside}\ngit commit -m x"),
        ("N1: false && nl cd $O && echo ok + nl + commit", f"false &&\n  cd {outside} && echo ok\ngit commit -m x"),
        ("N1: false && double nl cd $O + nl + commit", f"false &&\n\n  cd {outside}\ngit commit -m x"),
        ("N1 control: || { echo a && nl exit 1; } is conditional exit", f"cd {clean_repo} || {{ echo a &&\nexit 1; }}\ngit commit -m x"),
        ("N1 control: cd /nonexist || { echo a && nl exit 1; }", "cd /nonexist-mk-f313 || { echo a &&\nexit 1; }\ngit commit -m x"),
    ]:
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        _assert_blocks(_run_gate(payload, gate_env["config"]), label)

    # N2 (P2) & R3 P3-2: newline after completed &&/||/| line resets prev_op so cd $C PASSES
    for label, cmd in [
        ("N2: git fetch && git status + nl + cd $C + nl + commit", f"git fetch && git status\ncd {clean_repo}\ngit commit -m x"),
        ("N2: git fetch || true + nl + cd $C + nl + commit", f"git fetch || true\ncd {clean_repo}\ngit commit -m x"),
        ("N2: echo a | cat + nl + cd $C + nl + commit", f"echo a | cat\ncd {clean_repo}\ngit commit -m x"),
        ("N2: git fetch && (echo ok) + nl + cd $C + nl + commit", f"git fetch && (echo ok)\ncd {clean_repo}\ngit commit -m x"),
        ("N2: git fetch && { echo ok; } + nl + cd $C + nl + commit", f"git fetch && {{ echo ok; }}\ncd {clean_repo}\ngit commit -m x"),
        ("P3-2: cd $C || { echo a && echo b + nl + exit 1; }", f"cd {clean_repo} || {{ echo a && echo b\nexit 1; }}\ngit commit -m x"),
        ("P3-2: cd $C || { echo a || echo b + nl + exit 1; }", f"cd {clean_repo} || {{ echo a || echo b\nexit 1; }}\ngit commit -m x"),
        ("P3-2: cd $C || { echo a && echo b + nl + return 1; }", f"cd {clean_repo} || {{ echo a && echo b\nreturn 1; }}\ngit commit -m x"),
    ]:
        payload = json.dumps({"cwd": repo, "tool_input": {"command": cmd}})
        res = _run_gate(payload, gate_env["config"])
        assert res.returncode == 0
        assert res.stdout == "", f"{label}: unexpected block: {res.stdout}"
