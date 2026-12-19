#!/usr/bin/env python3
"""Shell command parser and target-repo resolver for hooks/voice-commit-gate.sh.

Extracted out of voice-commit-gate.sh so the Bash hook remains 100% compatible
with macOS Bash 3.2.57 (no heredocs inside command/process substitutions) while
keeping the ~1.6–2.0 ms pure-Bash fast path intact for non-commit commands.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys

ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIR_RE = re.compile(r"([0-9]*)(<<-|<<<|<<|>>|<>|>\||>&|<&|>|<)|(&>>|&>)")

PREFIX_KEYWORDS = {"!", "time", "coproc"}
SHELL_KEYWORDS = {
    "if", "then", "elif", "else", "do", "while", "until", "!", "time", "coproc", "{",
}
CONDITIONAL_KEYWORDS = {"if", "elif", "while", "until", "!"}
SHELL_INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh", "pdksh"}

GIT_OPTS_WITH_ARG = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--config-env", "--super-prefix", "--attr-source",
}
# Top-level git flags before the subcommand that print info/help and exit
# without executing any subcommand (e.g. `git --help commit`, `git --version commit`).
GIT_INFO_EXIT_OPTS = {
    "--help", "-h", "--version", "-v",
    "--html-path", "--man-path", "--info-path", "--exec-path",
}
GIT_BOOL_OPTS = {
    "-p", "--paginate", "-P", "--no-pager", "--no-replace-objects",
    "--no-lazy-fetch", "--no-optional-locks", "--no-advice", "--bare",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs", "--no-filters", "--no-external-diff",
}

COMMIT_LONG_OPTS_WITH_ARG = {
    "--message", "--file", "--reuse-message", "--reedit-message",
    "--fixup", "--squash", "--author", "--date", "--template",
    "--cleanup", "--trailer", "--pathspec-from-file",
}
COMMIT_SHORT_OPTS_WITH_ARG = {"m", "F", "C", "c", "t"}
# Short options with optional attached value (`-S[<keyid>]`, `-u[<mode>]`):
# consume only the remainder of the current token, never the next argv token.
COMMIT_SHORT_OPTS_OPT_ARG = {"S", "u"}

SUDO_OPTS_WITH_ARG = {
    "-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt",
    "-r", "--role", "-t", "--type", "-T", "--command-timeout",
    "-U", "--other-user", "-C", "--close-from", "-R", "--chroot",
}
STDBUF_OPTS_WITH_ARG = {"-i", "--input", "-o", "--output", "-e", "--error"}

MAX_RECURSION_DEPTH = 12
MAX_PARSE_DEPTH = 64
MAX_DIR_STATES = 16


class _ParseMemo:
    """Per-source memoization table keeping speculative $(( / $( scans linear."""

    __slots__ = ("arith_res", "subst_res")

    def __init__(self) -> None:
        self.arith_res: dict[int, tuple[bool, list[tuple[str, object]], int]] = {}
        self.subst_res: dict[int, tuple[list[tuple[str, object]], int, bool]] = {}


def has_dynamic_shell_ref(path: str) -> bool:
    return not path or "$" in path or "`" in path or path.startswith("~")


def resolve_path(base: str, path: str) -> str:
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(base, path))


def _is_accessible_dir(path: str) -> bool:
    return bool(path) and os.path.isdir(path) and os.access(path, os.X_OK)


def is_line_continuation(src: str, idx: int) -> int:
    """Return byte length of a backslash-newline continuation at idx, or 0."""
    if idx < len(src) and src[idx] == "\\":
        if idx + 1 < len(src) and src[idx + 1] == "\n":
            return 2
        if idx + 2 < len(src) and src[idx + 1] == "\r" and src[idx + 2] == "\n":
            return 3
    return 0


def _peek_empty_parens(src: str, open_idx: int) -> int:
    """If `src[open_idx]` is `(` followed only by blanks/continuations and `)`,
    return the index immediately after `)`, else -1.
    """
    n = len(src)
    j = open_idx + 1
    while j < n:
        lc = is_line_continuation(src, j)
        if lc:
            j += lc
            continue
        if src[j] in (" ", "\t", "\r"):
            j += 1
            continue
        if src[j] == ")":
            return j + 1
        return -1
    return -1


def is_commit_help_only(sub_args: list[str]) -> bool:
    """Return True iff `git commit` args request help rather than committing.

    Respects value-taking long and bundled short options (`-m -h`, `-am -h`,
    `-F --help`, `--author -h`, etc.), optional-attached short options
    (`-Shannah@example.com`, `-aShannah`, `-uh`), and `--` end-of-options.
    """
    k = 0
    total = len(sub_args)
    while k < total:
        arg = sub_args[k]
        if arg == "--":
            return False
        if arg in ("-h", "--help"):
            return True
        if arg.startswith("--"):
            if "=" in arg:
                k += 1
                continue
            if arg in COMMIT_LONG_OPTS_WITH_ARG:
                k += 2
                continue
            k += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            pos = 1
            arg_len = len(arg)
            consumed_next = False
            while pos < arg_len:
                ch = arg[pos]
                if ch == "h":
                    return True
                if ch in COMMIT_SHORT_OPTS_WITH_ARG:
                    if pos == arg_len - 1:
                        consumed_next = True
                    # Otherwise the remainder of `arg` (e.g. `-m-h`, `-am-h`) is the value.
                    break
                if ch in COMMIT_SHORT_OPTS_OPT_ARG:
                    # Optional attached arg (`-S[<keyid>]`, `-u[<mode>]`):
                    # remainder of this token is the optional value; never consumes next token.
                    break
                pos += 1
            k += 2 if consumed_next else 1
            continue
        k += 1
    return False


def _scan_backtick(src: str, start: int) -> tuple[str, int]:
    buf: list[str] = []
    n = len(src)
    j = start
    while j < n:
        lc = is_line_continuation(src, j)
        if lc:
            j += lc
            continue
        ch = src[j]
        if ch == "\\" and j + 1 < n and src[j + 1] in ("$", "`", "\\"):
            buf.append(src[j + 1])
            j += 2
        elif ch == "`":
            j += 1
            break
        else:
            buf.append(ch)
            j += 1
    return "".join(buf), j


def _tokenize_shell_cached(
    src: str,
    start: int,
    depth: int,
    memo: _ParseMemo,
) -> tuple[list[tuple[str, object]], int, bool]:
    """Memoized command-substitution scanner (`stop_on_rparen=True`) on `src`."""
    cached = memo.subst_res.get(start)
    if cached is not None:
        return cached
    ev, end_pos, closed = _tokenize_shell(src, start, True, depth, memo)
    res = (ev, end_pos, closed)
    memo.subst_res[start] = res
    return res


def _try_scan_arith(
    src: str,
    start: int,
    depth: int,
    memo: _ParseMemo,
) -> tuple[bool, list[tuple[str, object]], int]:
    """Try scanning a `((...))` or `$((...))` arithmetic expression after `((`.

    Memoized per `start` offset in `memo` so repeated unclosed `$((` or `((`
    constructs never exhibit exponential backtracking.

    Returns `(True, nested_events, end_pos)` when closed by `))` at depth 0, or
    `(False, [], start)` if unclosed or mismatched so the caller can backtrack
    to nested subshells.
    """
    cached = memo.arith_res.get(start)
    if cached is not None:
        return cached

    if depth >= MAX_PARSE_DEPTH or src.find(")", start) == -1:
        fail_fast: tuple[bool, list[tuple[str, object]], int] = (False, [], start)
        memo.arith_res[start] = fail_fast
        return fail_fast

    n = len(src)
    j = start
    paren_depth = 0
    sub_events: list[tuple[str, object]] = []

    while j < n:
        lc = is_line_continuation(src, j)
        if lc:
            j += lc
            continue
        ch = src[j]
        if ch == "\\" and j + 1 < n:
            j += 2
            continue
        if ch == "'":
            end = src.find("'", j + 1)
            j = n if end == -1 else end + 1
            continue
        if ch == "$" and j + 1 < n and src[j + 1] == "'":
            j += 2
            while j < n and src[j] != "'":
                if src[j] == "\\" and j + 1 < n:
                    j += 2
                else:
                    j += 1
            if j < n and src[j] == "'":
                j += 1
            continue
        if ch == '"':
            j += 1
            while j < n and src[j] != '"':
                lc2 = is_line_continuation(src, j)
                if lc2:
                    j += lc2
                    continue
                dc = src[j]
                if dc == "\\" and j + 1 < n and src[j + 1] in ('"', "\\", "$", "`"):
                    j += 2
                elif dc == "$" and j + 1 < n and src[j + 1] == "(":
                    if j + 2 < n and src[j + 2] == "(":
                        ok, inner_ev, next_j = _try_scan_arith(src, j + 3, depth + 1, memo)
                        if ok:
                            sub_events.extend(inner_ev)
                            j = next_j
                            continue
                    if depth + 1 < MAX_PARSE_DEPTH:
                        inner_ev, next_j, closed = _tokenize_shell_cached(
                            src, j + 2, depth + 1, memo
                        )
                        if not closed:
                            fail_res: tuple[bool, list[tuple[str, object]], int] = (
                                False,
                                [],
                                start,
                            )
                            memo.arith_res[start] = fail_res
                            return fail_res
                        sub_events.append(("push", "subshell"))
                        sub_events.extend(inner_ev)
                        sub_events.append(("pop", "subshell"))
                        j = next_j
                    else:
                        fail_res = (False, [], start)
                        memo.arith_res[start] = fail_res
                        return fail_res
                elif dc == "`":
                    inner, j = _scan_backtick(src, j + 1)
                    if depth < MAX_RECURSION_DEPTH:
                        inner_ev, _, _ = _tokenize_shell(inner, 0, False, depth + 1, _ParseMemo())
                        sub_events.append(("push", "subshell"))
                        sub_events.extend(inner_ev)
                        sub_events.append(("pop", "subshell"))
                else:
                    j += 1
            if j < n and src[j] == '"':
                j += 1
            continue
        if ch == "$" and j + 1 < n and src[j + 1] == "(":
            if j + 2 < n and src[j + 2] == "(":
                ok, inner_ev, next_j = _try_scan_arith(src, j + 3, depth + 1, memo)
                if ok:
                    sub_events.extend(inner_ev)
                    j = next_j
                    continue
            if depth + 1 < MAX_PARSE_DEPTH:
                inner_ev, next_j, closed = _tokenize_shell_cached(
                    src, j + 2, depth + 1, memo
                )
                if not closed:
                    fail_res = (False, [], start)
                    memo.arith_res[start] = fail_res
                    return fail_res
                sub_events.append(("push", "subshell"))
                sub_events.extend(inner_ev)
                sub_events.append(("pop", "subshell"))
                j = next_j
            else:
                fail_res = (False, [], start)
                memo.arith_res[start] = fail_res
                return fail_res
            continue
        if ch == "`":
            inner, j = _scan_backtick(src, j + 1)
            if depth < MAX_RECURSION_DEPTH:
                inner_ev, _, _ = _tokenize_shell(inner, 0, False, depth + 1, _ParseMemo())
                sub_events.append(("push", "subshell"))
                sub_events.extend(inner_ev)
                sub_events.append(("pop", "subshell"))
            continue
        if ch == "(":
            paren_depth += 1
            j += 1
            if paren_depth == 33 and src.count(")", j) < paren_depth + 2:
                fail_unbalanced: tuple[bool, list[tuple[str, object]], int] = (
                    False,
                    [],
                    start,
                )
                memo.arith_res[start] = fail_unbalanced
                return fail_unbalanced
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
                j += 1
                continue
            if j + 1 < n and src[j + 1] == ")":
                ok_res: tuple[bool, list[tuple[str, object]], int] = (
                    True,
                    sub_events,
                    j + 2,
                )
                memo.arith_res[start] = ok_res
                return ok_res
            fail_res = (False, [], start)
            memo.arith_res[start] = fail_res
            return fail_res
        j += 1

    fail_eof: tuple[bool, list[tuple[str, object]], int] = (False, [], start)
    memo.arith_res[start] = fail_eof
    return fail_eof


def _tokenize_shell(
    src: str,
    start: int = 0,
    stop_on_rparen: bool = False,
    depth: int = 0,
    memo: _ParseMemo | None = None,
) -> tuple[list[tuple[str, object]], int, bool]:
    """Tokenize shell source with full recursive quote/heredoc/nesting state.

    When `stop_on_rparen=True`, stops cleanly at the matching unquoted `)` that
    closes an enclosing `$(...)` substitution, preserving quote and heredoc
    state across arbitrary nesting depths.

    Returns `(events, end_pos, closed_by_rparen)`.
    """
    if memo is None:
        memo = _ParseMemo()

    n = len(src)
    i = start
    events: list[tuple[str, object]] = []
    cur_words: list[tuple[str, bool]] = []
    cur_stdin_payloads: list[str] = []
    cur_has_stderr_redir = False
    # Each entry: (delimiter, strip_tabs, target_stdin_payloads_list)
    heredocs: list[tuple[str, bool, list[str]]] = []
    expect_redir = False
    pending_heredoc: bool | None = None
    pending_herestring = False
    subshell_depth = 0
    case_stack: list[str] = []
    in_for_header = False
    pending_func_kw = False
    pending_func_maybe_parens = False

    def flush(next_op: str | None) -> None:
        nonlocal cur_words, cur_stdin_payloads, cur_has_stderr_redir
        if cur_words or cur_stdin_payloads:
            events.append(
                (
                    "cmd",
                    {
                        "words": cur_words,
                        "stdin_payloads": cur_stdin_payloads,
                        "has_stderr_redir": cur_has_stderr_redir,
                        "next_op": next_op,
                    },
                )
            )
            cur_words = []
            cur_stdin_payloads = []
            cur_has_stderr_redir = False
        elif events and events[-1][0] == "cmd" and next_op is not None:
            last_cmd = events[-1][1]
            if isinstance(last_cmd, dict) and last_cmd.get("next_op") is None:
                last_cmd["next_op"] = next_op
        if next_op is not None:
            events.append(("op", next_op))

    def at_cmd_start() -> bool:
        if not cur_words:
            return True
        idx_k = 0
        while idx_k < len(cur_words):
            w = cur_words[idx_k][0]
            if w in PREFIX_KEYWORDS:
                idx_k += 1
                if w == "time" and idx_k < len(cur_words) and cur_words[idx_k][0] == "-p":
                    idx_k += 1
                continue
            return False
        return True

    def emit_pending_prefixes() -> None:
        nonlocal cur_words, cur_stdin_payloads, cur_has_stderr_redir
        if cur_words:
            events.append(("prefix", [w for w, _ in cur_words]))
            cur_words = []
            cur_stdin_payloads = []
            cur_has_stderr_redir = False

    def flush_pending_func_def() -> None:
        nonlocal pending_func_maybe_parens
        if pending_func_maybe_parens:
            pending_func_maybe_parens = False
            events.append(("func_def", None))

    def read_pending_heredocs() -> None:
        nonlocal i
        if not heredocs:
            return
        for delim, strip_tabs, target_payloads in heredocs:
            body_lines: list[str] = []
            while i < n:
                nl = src.find("\n", i)
                if nl == -1:
                    line = src[i:]
                    i = n
                else:
                    line = src[i:nl]
                    i = nl + 1
                if line.endswith("\r"):
                    line = line[:-1]
                cmp_line = line.lstrip("\t") if strip_tabs else line
                if cmp_line == delim:
                    break
                body_lines.append(line.lstrip("\t") if strip_tabs else line)
            target_payloads.append("\n".join(body_lines))
        heredocs.clear()

    while i < n:
        lc = is_line_continuation(src, i)
        if lc:
            i += lc
            continue

        ch = src[i]
        if ch in (" ", "\t", "\r"):
            i += 1
            continue

        if ch == "\n":
            pending_func_kw = False
            flush_pending_func_def()
            if in_for_header:
                in_for_header = False
                cur_words = []
                cur_stdin_payloads = []
                cur_has_stderr_redir = False
            flush("\n")
            expect_redir = False
            pending_heredoc = None
            pending_herestring = False
            i += 1
            read_pending_heredocs()
            continue

        if ch == "#":
            nl = src.find("\n", i)
            i = n if nl == -1 else nl
            continue

        # Compound arithmetic command `(( ... ))` at command position or in `for ((...))`:
        # `<<` inside arithmetic is bitwise shift, never a heredoc.
        if (
            src.startswith("((", i)
            and (at_cmd_start() or in_for_header)
            and not expect_redir
            and (not case_stack or case_stack[-1] != "in_pattern")
        ):
            ok, arith_events, next_i = _try_scan_arith(src, i + 2, depth + 1, memo)
            if ok:
                flush_pending_func_def()
                if in_for_header:
                    in_for_header = False
                events.extend(arith_events)
                cur_words = []
                cur_stdin_payloads = []
                cur_has_stderr_redir = False
                i = next_i
                continue

        # Redirections starting with &>, &>>, <, >, or fd digits + </>
        # Must precede single-& separator check so `&>/dev/null` stays intact.
        if ch in "<>&0123456789":
            redir_m = REDIR_RE.match(src, i)
            if redir_m:
                fd_prefix = redir_m.group(1) or ""
                op = redir_m.group(2) or redir_m.group(3)
                if fd_prefix == "2" or op in ("&>", "&>>"):
                    cur_has_stderr_redir = True
                i = redir_m.end()
                if op == "<<-":
                    pending_heredoc = True
                    pending_herestring = False
                    expect_redir = True
                elif op == "<<":
                    pending_heredoc = False
                    pending_herestring = False
                    expect_redir = True
                elif op == "<<<":
                    pending_heredoc = None
                    pending_herestring = True
                    expect_redir = True
                else:
                    pending_heredoc = None
                    pending_herestring = False
                    expect_redir = True
                continue

        # Multi-character control operators
        if src.startswith(";;&", i):
            pending_func_kw = False
            pending_func_maybe_parens = False
            in_for_header = False
            flush(";;&")
            expect_redir = False
            if case_stack and case_stack[-1] == "in_body":
                case_stack[-1] = "in_pattern"
            i += 3
            continue
        if src.startswith((";;", ";&"), i):
            op2 = src[i : i + 2]
            pending_func_kw = False
            pending_func_maybe_parens = False
            in_for_header = False
            flush(op2)
            expect_redir = False
            if case_stack and case_stack[-1] == "in_body":
                case_stack[-1] = "in_pattern"
            i += 2
            continue
        if src.startswith(("&&", "||", "|&"), i):
            op2 = src[i : i + 2]
            pending_func_kw = False
            pending_func_maybe_parens = False
            in_for_header = False
            flush(op2)
            expect_redir = False
            i += 2
            continue
        if ch in (";", "|", "&"):
            if ch == "|" and case_stack and case_stack[-1] == "in_pattern":
                cur_words = []
                i += 1
                continue
            pending_func_kw = False
            pending_func_maybe_parens = False
            if in_for_header:
                in_for_header = False
                cur_words = []
                cur_stdin_payloads = []
                cur_has_stderr_redir = False
            flush(ch)
            expect_redir = False
            i += 1
            continue

        if ch == "(":
            if case_stack and case_stack[-1] == "in_pattern":
                i += 1
                continue
            # Function definition header: `function f()` or POSIX `f()`
            if pending_func_maybe_parens:
                end_parens = _peek_empty_parens(src, i)
                pending_func_maybe_parens = False
                events.append(("func_def", None))
                if end_parens != -1:
                    i = end_parens
                    continue
                # Otherwise `function f ( ... )` (subshell function body)
            elif (
                not expect_redir
                and not in_for_header
                and len(cur_words) == 1
                and not cur_words[0][1]
                and cur_words[0][0] not in PREFIX_KEYWORDS
            ):
                end_parens = _peek_empty_parens(src, i)
                if end_parens != -1:
                    cur_words = []
                    cur_stdin_payloads = []
                    cur_has_stderr_redir = False
                    events.append(("func_def", None))
                    i = end_parens
                    continue
            if cur_words and at_cmd_start():
                emit_pending_prefixes()
            else:
                flush(None)
            expect_redir = False
            subshell_depth += 1
            events.append(("push", "subshell"))
            i += 1
            continue

        if ch == ")":
            if case_stack and case_stack[-1] == "in_pattern":
                case_stack[-1] = "in_body"
                cur_words = []
                cur_stdin_payloads = []
                cur_has_stderr_redir = False
                i += 1
                continue
            pending_func_kw = False
            pending_func_maybe_parens = False
            if subshell_depth > 0:
                flush(None)
                expect_redir = False
                subshell_depth -= 1
                events.append(("pop", "subshell"))
                i += 1
                continue
            if stop_on_rparen:
                flush(None)
                return events, i + 1, True
            flush(None)
            expect_redir = False
            events.append(("pop", "subshell"))
            i += 1
            continue

        # Read a single shell word
        buf: list[str] = []
        any_quote = False
        any_quote_before_eq = False
        seen_eq = False
        saw_token = False

        while i < n:
            lc = is_line_continuation(src, i)
            if lc:
                i += lc
                continue

            ch = src[i]
            if ch in (" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"):
                break
            if ch == "\\" and i + 1 < n:
                any_quote = True
                if not seen_eq:
                    any_quote_before_eq = True
                saw_token = True
                buf.append(src[i + 1])
                i += 2
                continue
            if ch == "'":
                any_quote = True
                if not seen_eq:
                    any_quote_before_eq = True
                saw_token = True
                i += 1
                end = src.find("'", i)
                if end == -1:
                    buf.append(src[i:])
                    i = n
                else:
                    buf.append(src[i:end])
                    i = end + 1
                continue
            if ch == "$" and i + 1 < n and src[i + 1] == "'":
                any_quote = True
                if not seen_eq:
                    any_quote_before_eq = True
                saw_token = True
                i += 2
                while i < n and src[i] != "'":
                    if src[i] == "\\" and i + 1 < n:
                        buf.append(src[i + 1])
                        i += 2
                    else:
                        buf.append(src[i])
                        i += 1
                if i < n and src[i] == "'":
                    i += 1
                continue
            if ch == '"':
                any_quote = True
                if not seen_eq:
                    any_quote_before_eq = True
                saw_token = True
                i += 1
                while i < n and src[i] != '"':
                    lc2 = is_line_continuation(src, i)
                    if lc2:
                        i += lc2
                        continue
                    dc = src[i]
                    if dc == "\\" and i + 1 < n and src[i + 1] in ('"', "\\", "$", "`"):
                        buf.append(src[i + 1])
                        i += 2
                    elif dc == "$" and i + 1 < n and src[i + 1] == "(":
                        if i + 2 < n and src[i + 2] == "(":
                            ok, arith_ev, next_i = _try_scan_arith(
                                src, i + 3, depth + 1, memo
                            )
                            if ok:
                                events.extend(arith_ev)
                                buf.append("$(())")
                                i = next_i
                                continue
                        if depth + 1 < MAX_PARSE_DEPTH:
                            inner_ev, i, _ = _tokenize_shell_cached(
                                src, i + 2, depth + 1, memo
                            )
                            events.append(("push", "subshell"))
                            events.extend(inner_ev)
                            events.append(("pop", "subshell"))
                        else:
                            i += 2
                        buf.append("$()")
                    elif dc == "`":
                        inner, i = _scan_backtick(src, i + 1)
                        if depth < MAX_RECURSION_DEPTH:
                            inner_ev, _, _ = _tokenize_shell(
                                inner, 0, False, depth + 1, _ParseMemo()
                            )
                            events.append(("push", "subshell"))
                            events.extend(inner_ev)
                            events.append(("pop", "subshell"))
                        buf.append("``")
                    else:
                        buf.append(dc)
                        i += 1
                if i < n and src[i] == '"':
                    i += 1
                continue
            if ch == "$" and i + 1 < n and src[i + 1] == "(":
                saw_token = True
                if i + 2 < n and src[i + 2] == "(":
                    ok, arith_ev, next_i = _try_scan_arith(src, i + 3, depth + 1, memo)
                    if ok:
                        events.extend(arith_ev)
                        buf.append("$(())")
                        i = next_i
                        continue
                if depth + 1 < MAX_PARSE_DEPTH:
                    inner_ev, i, _ = _tokenize_shell_cached(src, i + 2, depth + 1, memo)
                    events.append(("push", "subshell"))
                    events.extend(inner_ev)
                    events.append(("pop", "subshell"))
                else:
                    i += 2
                buf.append("$()")
                continue
            if ch == "`":
                saw_token = True
                inner, i = _scan_backtick(src, i + 1)
                if depth < MAX_RECURSION_DEPTH:
                    inner_ev, _, _ = _tokenize_shell(
                        inner, 0, False, depth + 1, _ParseMemo()
                    )
                    events.append(("push", "subshell"))
                    events.extend(inner_ev)
                    events.append(("pop", "subshell"))
                buf.append("``")
                continue
            if ch == "=" and not seen_eq:
                seen_eq = True
            saw_token = True
            buf.append(ch)
            i += 1

        if not saw_token:
            continue

        word = "".join(buf)
        if pending_heredoc is not None:
            heredocs.append((word, pending_heredoc, cur_stdin_payloads))
            pending_heredoc = None
            expect_redir = False
            continue
        if pending_herestring:
            cur_stdin_payloads.append(word)
            pending_herestring = False
            expect_redir = False
            continue
        if expect_redir:
            expect_redir = False
            continue

        if case_stack:
            top_case = case_stack[-1]
            if top_case == "wait_in":
                if not any_quote and word == "in" and len(cur_words) >= 2:
                    case_stack[-1] = "in_pattern"
                    cur_words = []
                    continue
                cur_words.append((word, False))
                continue
            if top_case == "in_pattern":
                if not any_quote and word == "esac" and not cur_words:
                    case_stack.pop()
                    events.append(("cond_end", "case"))
                    continue
                cur_words.append((word, False))
                continue
            if top_case == "in_body" and not any_quote and word == "esac" and not cur_words:
                case_stack.pop()
                events.append(("cond_end", "case"))
                continue

        if in_for_header:
            # Consume `for var in ...` header words (any embedded $(...) was
            # already tokenized above) without executing them as commands.
            continue

        if pending_func_kw:
            pending_func_kw = False
            pending_func_maybe_parens = True
            continue

        if pending_func_maybe_parens:
            pending_func_maybe_parens = False
            events.append(("func_def", None))

        if not any_quote and at_cmd_start():
            if word == "{":
                emit_pending_prefixes()
                events.append(("group_start", "{"))
                continue
            if word == "}" and not cur_words:
                events.append(("group_end", "}"))
                continue
            if word == "if":
                emit_pending_prefixes()
                events.append(("cond_start", "if"))
                continue
            if word in ("then", "elif", "else") and not cur_words:
                events.append(("cond_mid", word))
                continue
            if word == "fi" and not cur_words:
                events.append(("cond_end", "if"))
                continue
            if word in ("while", "until"):
                emit_pending_prefixes()
                events.append(("cond_start", "loop"))
                continue
            if word in ("for", "select"):
                emit_pending_prefixes()
                events.append(("cond_start", "loop"))
                in_for_header = True
                continue
            if word == "do" and not cur_words:
                events.append(("cond_mid", "do"))
                continue
            if word == "done" and not cur_words:
                events.append(("cond_end", "loop"))
                continue
            if word == "case":
                emit_pending_prefixes()
                case_stack.append("wait_in")
                events.append(("cond_start", "case"))
                cur_words = [("case", False)]
                continue
            if word == "function" and not cur_words:
                pending_func_kw = True
                continue

        is_env = (not any_quote_before_eq) and bool(ENV_ASSIGN_RE.match(word))
        cur_words.append((word, is_env))

    flush_pending_func_def()
    if in_for_header:
        cur_words = []
        cur_stdin_payloads = []
        cur_has_stderr_redir = False
    flush(None)
    return events, i, False


def tokenize_shell(src: str) -> list[tuple[str, object]]:
    events, _, _ = _tokenize_shell(src, 0, False, 0, _ParseMemo())
    return events


def _split_env_s(spec: str) -> list[tuple[str, bool]]:
    try:
        parts = shlex.split(spec, posix=True)
    except ValueError:
        parts = spec.split()
    return [(p, False) for p in parts]


def _merge_dir_states(
    primary: list[tuple[str, str]],
    secondary: list[tuple[str, str]],
    *,
    preserve_dir: str | None = None,
) -> list[tuple[str, str]]:
    """Merge `(cur_dir, old_dir)` state lists bounded by `MAX_DIR_STATES`.

    Never evicts any state whose `cur_dir == preserve_dir` (the initial cwd)
    when present in either input list, and prioritizes accessible existing
    directories ahead of nonexistent paths.
    """
    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in primary:
        if pair not in seen:
            seen.add(pair)
            deduped.append(pair)
    for pair in secondary:
        if pair not in seen:
            seen.add(pair)
            deduped.append(pair)

    if len(deduped) <= MAX_DIR_STATES:
        return deduped

    pinned: list[tuple[str, str]] = []
    accessible: list[tuple[str, str]] = []
    other: list[tuple[str, str]] = []
    for pair in deduped:
        if preserve_dir and pair[0] == preserve_dir:
            pinned.append(pair)
        elif _is_accessible_dir(pair[0]):
            accessible.append(pair)
        else:
            other.append(pair)

    result: list[tuple[str, str]] = []
    used: set[tuple[str, str]] = set()

    def _add(pair: tuple[str, str]) -> None:
        if len(result) < MAX_DIR_STATES and pair not in used:
            used.add(pair)
            result.append(pair)

    for pair in pinned:
        _add(pair)

    seen_cur: set[str] = {p[0] for p in result}
    deferred_acc: list[tuple[str, str]] = []
    for pair in accessible:
        if pair[0] not in seen_cur:
            seen_cur.add(pair[0])
            _add(pair)
        else:
            deferred_acc.append(pair)
    for pair in deferred_acc:
        _add(pair)
    for pair in other:
        _add(pair)

    return result


def _extract_cmd_name(words: list[tuple[str, bool]]) -> str | None:
    """Return the command name after stripping leading keywords and env assigns."""
    idx = 0
    while idx < len(words) and words[idx][0] in SHELL_KEYWORDS:
        kw = words[idx][0]
        idx += 1
        if kw == "time" and idx < len(words) and words[idx][0] == "-p":
            idx += 1
    while idx < len(words) and words[idx][1]:
        idx += 1
    if idx < len(words):
        return words[idx][0]
    return None


def _or_branch_terminates(events: list[tuple[str, object]], cd_ev_idx: int) -> bool:
    """Return True iff `cd ... || <rhs>` unambiguously terminates the shell on failure.

    Recognizes `|| exit ...`, `|| return ...`, and `|| { ...; exit/return ...; }`
    when the handler does not run in a subshell (not piped or backgrounded).
    """
    n = len(events)
    k = cd_ev_idx + 1
    if k >= n or events[k] != ("op", "||"):
        return False
    k += 1
    while k < n and events[k] == ("op", "\n"):
        k += 1
    if k >= n:
        return False

    kind, payload = events[k]
    if kind == "cmd" and isinstance(payload, dict):
        cmd_name = _extract_cmd_name(payload["words"])
        if cmd_name not in ("exit", "return"):
            return False
        next_op = payload.get("next_op")
        if next_op in ("|", "|&", "&"):
            return False
        return True

    if kind == "group_start":
        # Match `{ ...; exit/return ...; }` and verify the brace group itself is
        # not piped or backgrounded and ends with an unconditional exit/return.
        brace_depth = 1
        inner_cond_depth = 0
        inner_subshell_depth = 0
        last_top_cmd_terminates = False
        inner_prev_op: str | None = None
        m = k + 1
        while m < n and brace_depth > 0:
            mk, mp = events[m]
            if mk == "group_start":
                brace_depth += 1
            elif mk == "group_end":
                brace_depth -= 1
                if brace_depth == 0:
                    break
            elif brace_depth == 1:
                if mk == "push":
                    inner_subshell_depth += 1
                elif mk == "pop":
                    if inner_subshell_depth > 0:
                        inner_subshell_depth -= 1
                elif inner_subshell_depth == 0:
                    if mk == "cond_start":
                        inner_cond_depth += 1
                    elif mk == "cond_end":
                        if inner_cond_depth > 0:
                            inner_cond_depth -= 1
                    elif mk == "op" and isinstance(mp, str):
                        if (
                            mp == "\n"
                            and inner_prev_op in ("&&", "||", "|", "|&")
                            and m > 0
                            and events[m - 1][0] == "op"
                        ):
                            pass
                        else:
                            inner_prev_op = mp
                    elif mk == "cmd" and isinstance(mp, dict) and inner_cond_depth == 0:
                        cn = _extract_cmd_name(mp["words"])
                        nop = mp.get("next_op")
                        last_top_cmd_terminates = (
                            cn in ("exit", "return")
                            and inner_prev_op not in ("&&", "||", "|", "|&")
                            and nop not in ("|", "|&", "&")
                        )
            m += 1
        if brace_depth != 0 or not last_top_cmd_terminates:
            return False
        if m + 1 < n and events[m + 1][0] == "op" and events[m + 1][1] in ("|", "|&", "&"):
            return False
        return True

    return False


def _parse_shell_wrapper(
    words: list[tuple[str, bool]], start_idx: int
) -> tuple[bool, str | None, bool, bool]:
    """Parse `bash`/`sh`/`zsh`/`dash`/`ksh` flags.

    Returns `(is_noexec, c_payload, expects_stdin, has_script_file)`.
    """
    k = start_idx + 1
    total = len(words)
    has_c = False
    has_s = False
    is_noexec = False

    while k < total:
        arg = words[k][0]
        if arg == "--":
            k += 1
            break
        if arg == "-":
            k += 1
            break
        if arg in ("-o", "+o"):
            k += 2
            continue
        if arg in ("--rcfile", "--init-file"):
            k += 2
            continue
        if arg.startswith("--"):
            if arg in ("--help", "--version"):
                is_noexec = True
            k += 1
            continue
        if arg.startswith("+"):
            k += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            flags = arg[1:]
            if "c" in flags:
                has_c = True
            if "s" in flags:
                has_s = True
            if "n" in flags:
                is_noexec = True
            k += 2 if "o" in flags else 1
            continue
        break

    if is_noexec:
        return True, None, False, False
    if has_c:
        payload = words[k][0] if k < total else None
        return False, payload, False, False
    has_script_file = (not has_s) and (k < total)
    return False, None, (not has_script_file), has_script_file


def _extract_from_source(
    command: str,
    dir_states: list[tuple[str, str]],
    exported_skip: bool,
    inherited_git_dir: str,
    inherited_work_tree: str,
    targets: list[tuple[str, str, str]],
    seen: set[tuple[str, str, str]],
    depth: int,
    base_cwd: str,
) -> tuple[list[tuple[str, str]], bool]:
    if depth > MAX_RECURSION_DEPTH:
        return dir_states, exported_skip

    states = list(dir_states)
    and_chain_fallback: list[tuple[str, str]] | None = None
    prev_op: str | None = None
    stmt_start_state: tuple[list[tuple[str, str]], bool] = (list(states), exported_skip)
    pipe_start_state: tuple[list[tuple[str, str]], bool] = (list(states), exported_skip)
    in_pipeline = False
    cond_depth = 0
    pending_func_body = False
    pending_cond_prefix = False
    pending_isolate_prefix = False
    piped_payloads: list[str] = []

    # Unified compound scope stack for subshells `( ... )`, brace groups `{ ... }`,
    # and conditional/loop blocks (`if ... fi`, `for/while/until ... done`, `case ... esac`).
    scope_stack: list[dict[str, object]] = []

    def push_scope(
        frame_kind: str,
        *,
        isolate: bool,
        cond_kind: object = None,
        enter_cond: bool = False,
    ) -> None:
        nonlocal pending_func_body, pending_cond_prefix, pending_isolate_prefix
        nonlocal prev_op, and_chain_fallback, in_pipeline, cond_depth
        nonlocal stmt_start_state, pipe_start_state, piped_payloads
        scope_stack.append(
            {
                "kind": frame_kind,
                "cond_kind": cond_kind,
                "isolate": isolate,
                "states": list(states),
                "exported_skip": exported_skip,
                "prev_op": prev_op,
                "and_chain_fallback": (
                    list(and_chain_fallback)
                    if and_chain_fallback is not None
                    else None
                ),
                "stmt_start_state": (list(stmt_start_state[0]), stmt_start_state[1]),
                "pipe_start_state": (list(pipe_start_state[0]), pipe_start_state[1]),
                "in_pipeline": in_pipeline,
                "cond_depth": cond_depth,
            }
        )
        pending_func_body = False
        pending_cond_prefix = False
        pending_isolate_prefix = False
        prev_op = None
        and_chain_fallback = None
        in_pipeline = False
        if isolate and not enter_cond:
            cond_depth = 0
        elif enter_cond:
            cond_depth += 1
        stmt_start_state = (list(states), exported_skip)
        pipe_start_state = (list(states), exported_skip)
        piped_payloads = []

    def pop_scope(frame_kind: str, *, cond_kind: object = None) -> None:
        nonlocal states, exported_skip, prev_op, and_chain_fallback
        nonlocal stmt_start_state, pipe_start_state, in_pipeline, cond_depth, piped_payloads
        piped_payloads = []
        for s_idx in range(len(scope_stack) - 1, -1, -1):
            entry = scope_stack[s_idx]
            if entry["kind"] == frame_kind and (
                cond_kind is None or entry["cond_kind"] == cond_kind
            ):
                frame = scope_stack.pop(s_idx)
                if frame["isolate"]:
                    states = list(frame["states"])  # type: ignore[arg-type]
                    exported_skip = bool(frame["exported_skip"])
                    prev_op = frame["prev_op"]  # type: ignore[assignment]
                else:
                    if in_pipeline:
                        states = list(pipe_start_state[0])
                        exported_skip = pipe_start_state[1]
                    if and_chain_fallback is not None:
                        states = _merge_dir_states(
                            and_chain_fallback, states, preserve_dir=base_cwd
                        )
                    prev_op = None
                and_chain_fallback = frame["and_chain_fallback"]  # type: ignore[assignment]
                stmt_start_state = frame["stmt_start_state"]  # type: ignore[assignment]
                pipe_start_state = frame["pipe_start_state"]  # type: ignore[assignment]
                in_pipeline = bool(frame["in_pipeline"])
                cond_depth = int(frame["cond_depth"])  # type: ignore[arg-type]
                break

    events = tokenize_shell(command)

    for ev_idx, (kind, payload) in enumerate(events):
        if kind == "func_def":
            pending_func_body = True
            continue

        if kind == "prefix":
            assert isinstance(payload, list)
            if "!" in payload:
                pending_cond_prefix = True
            if "coproc" in payload:
                pending_isolate_prefix = True
            continue

        if kind == "push":
            push_scope("subshell", isolate=True)
            continue

        if kind == "pop":
            pop_scope("subshell")
            continue

        if kind == "group_start":
            isolate = pending_func_body or pending_isolate_prefix
            added_cond = (not isolate) and (
                prev_op in ("&&", "||") or pending_cond_prefix
            )
            push_scope("brace", isolate=isolate, enter_cond=added_cond)
            continue

        if kind == "group_end":
            pop_scope("brace")
            continue

        if kind == "cond_start":
            isolate = pending_func_body or pending_isolate_prefix
            push_scope("cond", isolate=isolate, cond_kind=payload, enter_cond=True)
            continue

        if kind == "cond_mid":
            if in_pipeline:
                states = list(pipe_start_state[0])
                exported_skip = pipe_start_state[1]
                in_pipeline = False
            if and_chain_fallback is not None:
                states = _merge_dir_states(
                    and_chain_fallback, states, preserve_dir=base_cwd
                )
                and_chain_fallback = None
            prev_op = None
            stmt_start_state = (list(states), exported_skip)
            pipe_start_state = (list(states), exported_skip)
            piped_payloads = []
            continue

        if kind == "cond_end":
            pop_scope("cond", cond_kind=payload)
            continue

        if kind == "op":
            assert isinstance(payload, str)
            op = payload
            # Newlines right after &&, ||, |, |& are line continuations in shell
            # grammar, not statement terminators.
            if (
                op == "\n"
                and prev_op in ("&&", "||", "|", "|&")
                and ev_idx > 0
                and events[ev_idx - 1][0] == "op"
            ):
                continue
            if op == "\n" and pending_func_body:
                continue

            pending_func_body = False
            pending_cond_prefix = False
            pending_isolate_prefix = False

            if op in ("|", "|&"):
                in_pipeline = True
                states = list(pipe_start_state[0])
                exported_skip = pipe_start_state[1]
                prev_op = op
                continue

            piped_payloads = []
            if in_pipeline:
                states = list(pipe_start_state[0])
                exported_skip = pipe_start_state[1]
                in_pipeline = False

            if op == "&":
                states = list(stmt_start_state[0])
                exported_skip = stmt_start_state[1]
                and_chain_fallback = None
                stmt_start_state = (list(states), exported_skip)
                pipe_start_state = (list(states), exported_skip)
                prev_op = op
                continue

            if op != "&&" and and_chain_fallback is not None:
                states = _merge_dir_states(
                    and_chain_fallback, states, preserve_dir=base_cwd
                )
                and_chain_fallback = None

            if op in (";", "\n", ";;", ";&", ";;&"):
                stmt_start_state = (list(states), exported_skip)
                pipe_start_state = (list(states), exported_skip)
            elif op in ("&&", "||"):
                pipe_start_state = (list(states), exported_skip)

            prev_op = op
            continue

        assert kind == "cmd" and isinstance(payload, dict)
        words: list[tuple[str, bool]] = list(payload["words"])
        stdin_payloads: list[str] = list(payload["stdin_payloads"])
        has_stderr_redir: bool = bool(payload["has_stderr_redir"])
        next_op: str | None = payload["next_op"]

        pending_func_body = False
        had_cond_prefix = pending_cond_prefix
        had_isolate_prefix = pending_isolate_prefix
        pending_cond_prefix = False
        pending_isolate_prefix = False

        incoming_pipe = piped_payloads
        piped_payloads = []

        idx = 0
        had_conditional_kw = had_cond_prefix
        is_coproc = had_isolate_prefix
        while idx < len(words) and words[idx][0] in SHELL_KEYWORDS:
            kw = words[idx][0]
            if kw in CONDITIONAL_KEYWORDS:
                had_conditional_kw = True
            if kw == "coproc":
                is_coproc = True
            idx += 1
            if kw == "time" and idx < len(words) and words[idx][0] == "-p":
                idx += 1

        if idx < len(words):
            cmd_skip = exported_skip
            env_git_dir = inherited_git_dir
            env_work_tree = inherited_work_tree
            while idx < len(words) and words[idx][1]:
                assign = words[idx][0]
                if assign == "VOICEGATE=skip":
                    cmd_skip = True
                elif assign.startswith("GIT_DIR="):
                    env_git_dir = assign.split("=", 1)[1]
                elif assign.startswith("GIT_WORK_TREE="):
                    env_work_tree = assign.split("=", 1)[1]
                idx += 1

            if idx < len(words):
                cmd_name = words[idx][0]
                in_non_mutating_scope = (
                    is_coproc or in_pipeline or next_op in ("|", "|&")
                )

                if cmd_name == "export":
                    if (
                        not in_non_mutating_scope
                        and prev_op not in ("&&", "||")
                        and cond_depth == 0
                        and not had_conditional_kw
                    ):
                        for tok, _ in words[idx + 1 :]:
                            if tok == "VOICEGATE=skip":
                                exported_skip = True
                elif cmd_name == "cd":
                    j = idx + 1
                    while j < len(words) and words[j][0].startswith("-") and words[j][0] != "-":
                        opt = words[j][0]
                        j += 1
                        if opt == "--":
                            break
                    prior_states = list(states)
                    next_states: list[tuple[str, str]] = []
                    all_targets_ok = True

                    if j < len(words):
                        dest = words[j][0]
                        if dest == "-":
                            for cur_d, old_d in prior_states:
                                if old_d:
                                    next_states.append((old_d, cur_d))
                                    if not _is_accessible_dir(old_d):
                                        all_targets_ok = False
                                else:
                                    next_states.append((cur_d, old_d))
                                    all_targets_ok = False
                        elif has_dynamic_shell_ref(dest):
                            next_states = list(prior_states)
                            all_targets_ok = False
                        else:
                            for cur_d, _old_d in prior_states:
                                target = resolve_path(cur_d, dest)
                                next_states.append((target, cur_d))
                                if not _is_accessible_dir(target):
                                    all_targets_ok = False
                    else:
                        home = os.environ.get("HOME", "").replace("\x00", "")
                        if home:
                            norm_home = os.path.normpath(home)
                            for cur_d, _old_d in prior_states:
                                next_states.append((norm_home, cur_d))
                            if not _is_accessible_dir(norm_home):
                                all_targets_ok = False
                        else:
                            next_states = list(prior_states)
                            all_targets_ok = False

                    if in_non_mutating_scope:
                        # Pipeline stage (`cd $O | cat`, `echo x | cd $O`) or
                        # `coproc cd $O`: never mutates the outer shell cwd.
                        pass
                    else:
                        cd_is_conditional = (
                            prev_op in ("&&", "||")
                            or cond_depth > 0
                            or had_conditional_kw
                        )
                        or_terminates = (
                            next_op == "||" and _or_branch_terminates(events, ev_idx)
                        )
                        if not all_targets_ok:
                            cd_may_fail = True
                        elif next_op == "||":
                            cd_may_fail = not or_terminates
                        elif has_stderr_redir:
                            cd_may_fail = True
                        else:
                            cd_may_fail = False

                        if not cd_is_conditional and not cd_may_fail:
                            # Unconditional top-level `cd` to an existing accessible
                            # directory (plain, followed by `&&`, or followed by
                            # `|| exit`/`|| return`): transition cleanly.
                            states = (
                                _merge_dir_states(next_states, [], preserve_dir=None)
                                or prior_states
                            )
                        elif (
                            next_op == "&&"
                            and prev_op != "||"
                            and not had_conditional_kw
                        ):
                            # Downstream `&&` commands only run if `cd` succeeded,
                            # while commands after the `&&` chain may still run in
                            # `prior_states` if `cd` (or an earlier `&&` guard) failed.
                            if and_chain_fallback is None:
                                and_chain_fallback = list(prior_states)
                            else:
                                and_chain_fallback = _merge_dir_states(
                                    and_chain_fallback,
                                    prior_states,
                                    preserve_dir=base_cwd,
                                )
                            states = (
                                _merge_dir_states(next_states, [], preserve_dir=None)
                                or prior_states
                            )
                        else:
                            # Conditionally/fallibly executed `cd`: retain prior
                            # states first (never evicting `base_cwd`) plus target.
                            states = _merge_dir_states(
                                prior_states, next_states, preserve_dir=base_cwd
                            )
                elif cmd_name == "eval":
                    j = idx + 1
                    if j < len(words) and words[j][0] == "--":
                        j += 1
                    eval_src = " ".join(w for w, _ in words[j:])
                    if eval_src.strip():
                        prior_states = list(states)
                        eval_states, eval_skip = _extract_from_source(
                            eval_src,
                            states,
                            cmd_skip,
                            env_git_dir,
                            env_work_tree,
                            targets,
                            seen,
                            depth + 1,
                            base_cwd,
                        )
                        if not in_non_mutating_scope:
                            eval_is_conditional = (
                                prev_op in ("&&", "||")
                                or cond_depth > 0
                                or had_conditional_kw
                            )
                            if eval_is_conditional:
                                if (
                                    next_op == "&&"
                                    and prev_op != "||"
                                    and not had_conditional_kw
                                ):
                                    if and_chain_fallback is None:
                                        and_chain_fallback = list(prior_states)
                                    else:
                                        and_chain_fallback = _merge_dir_states(
                                            and_chain_fallback,
                                            prior_states,
                                            preserve_dir=base_cwd,
                                        )
                                    states = eval_states
                                else:
                                    states = _merge_dir_states(
                                        prior_states, eval_states, preserve_dir=base_cwd
                                    )
                            else:
                                states = eval_states
                                if eval_skip:
                                    exported_skip = True
                else:
                    # Track potential pipe payloads (`cat <<EOF | bash`, `echo '...' | sh`).
                    if next_op in ("|", "|&"):
                        base_pipe_cmd = os.path.basename(cmd_name)
                        if base_pipe_cmd == "cat" and stdin_payloads:
                            piped_payloads = list(stdin_payloads)
                        elif base_pipe_cmd == "echo":
                            arg_start = idx + 1
                            while arg_start < len(words) and words[arg_start][0] in ("-n", "-e", "-E"):
                                arg_start += 1
                            if arg_start < len(words):
                                piped_payloads = [" ".join(w for w, _ in words[arg_start:])]
                        elif base_pipe_cmd == "printf" and idx + 1 < len(words):
                            piped_payloads = [" ".join(w for w, _ in words[idx + 1 :])]

                    # Unwrap prefix wrappers (`command`, `env` incl. `-S`, `exec`,
                    # `nohup`, `nice`, `timeout`, `sudo`, `stdbuf`).
                    cmd_states = list(states)
                    query_only = False
                    while idx < len(words):
                        w = words[idx][0]
                        wb = os.path.basename(w)
                        if w == "command":
                            idx += 1
                            while idx < len(words) and words[idx][0].startswith("-"):
                                opt = words[idx][0]
                                idx += 1
                                if opt == "--":
                                    break
                                if "v" in opt or "V" in opt:
                                    query_only = True
                            continue
                        if wb == "env":
                            idx += 1
                            while idx < len(words):
                                opt = words[idx][0]
                                if opt == "--":
                                    idx += 1
                                    break
                                if opt in ("-u", "--unset"):
                                    idx += 2
                                    continue
                                if opt in ("-S", "--split-string"):
                                    if idx + 1 < len(words):
                                        spliced = _split_env_s(words[idx + 1][0])
                                        words = words[:idx] + spliced + words[idx + 2 :]
                                        continue
                                    idx += 1
                                    continue
                                if opt.startswith("-S") and len(opt) > 2:
                                    spliced = _split_env_s(opt[2:])
                                    words = words[:idx] + spliced + words[idx + 1 :]
                                    continue
                                if opt.startswith("--split-string="):
                                    spliced = _split_env_s(opt.split("=", 1)[1])
                                    words = words[:idx] + spliced + words[idx + 1 :]
                                    continue
                                if opt in ("-C", "--chdir") and idx + 1 < len(words):
                                    dest = words[idx + 1][0]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 2
                                    continue
                                if opt.startswith("-C") and len(opt) > 2:
                                    dest = opt[2:]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 1
                                    continue
                                if opt.startswith("--chdir="):
                                    dest = opt.split("=", 1)[1]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 1
                                    continue
                                if opt.startswith("-"):
                                    idx += 1
                                    continue
                                if ENV_ASSIGN_RE.match(opt):
                                    if opt == "VOICEGATE=skip":
                                        cmd_skip = True
                                    elif opt.startswith("GIT_DIR="):
                                        env_git_dir = opt.split("=", 1)[1]
                                    elif opt.startswith("GIT_WORK_TREE="):
                                        env_work_tree = opt.split("=", 1)[1]
                                    idx += 1
                                    continue
                                break
                            continue
                        if wb == "sudo":
                            idx += 1
                            while idx < len(words):
                                opt = words[idx][0]
                                if opt == "--":
                                    idx += 1
                                    break
                                if opt in ("-V", "--version", "--help"):
                                    query_only = True
                                    idx += 1
                                    continue
                                if opt in ("-D", "--chdir") and idx + 1 < len(words):
                                    dest = words[idx + 1][0]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 2
                                    continue
                                if opt.startswith("-D") and len(opt) > 2:
                                    dest = opt[2:]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 1
                                    continue
                                if opt.startswith("--chdir="):
                                    dest = opt.split("=", 1)[1]
                                    if not has_dynamic_shell_ref(dest):
                                        cmd_states = _merge_dir_states(
                                            [(resolve_path(c, dest), c) for c, _ in cmd_states],
                                            [],
                                            preserve_dir=None,
                                        )
                                    idx += 1
                                    continue
                                if opt in SUDO_OPTS_WITH_ARG:
                                    idx += 2
                                    continue
                                if opt.startswith("-"):
                                    idx += 1
                                    continue
                                if ENV_ASSIGN_RE.match(opt):
                                    if opt == "VOICEGATE=skip":
                                        cmd_skip = True
                                    elif opt.startswith("GIT_DIR="):
                                        env_git_dir = opt.split("=", 1)[1]
                                    elif opt.startswith("GIT_WORK_TREE="):
                                        env_work_tree = opt.split("=", 1)[1]
                                    idx += 1
                                    continue
                                break
                            continue
                        if wb == "stdbuf":
                            idx += 1
                            while idx < len(words):
                                opt = words[idx][0]
                                if opt == "--":
                                    idx += 1
                                    break
                                if opt in ("--help", "--version"):
                                    query_only = True
                                    idx += 1
                                    continue
                                if opt in STDBUF_OPTS_WITH_ARG:
                                    idx += 2
                                    continue
                                if opt.startswith("-"):
                                    idx += 1
                                    continue
                                break
                            continue
                        if w == "exec":
                            idx += 1
                            while idx < len(words) and words[idx][0].startswith("-"):
                                opt = words[idx][0]
                                idx += 1
                                if opt == "--":
                                    break
                                if opt == "-a" and idx < len(words):
                                    idx += 1
                            continue
                        if wb == "nohup":
                            idx += 1
                            continue
                        if wb == "nice":
                            idx += 1
                            if idx < len(words) and words[idx][0] == "-n":
                                idx += 2
                            elif idx < len(words) and words[idx][0].startswith(("--adjustment=", "-")):
                                idx += 1
                            continue
                        if wb == "timeout":
                            idx += 1
                            while idx < len(words) and words[idx][0].startswith("-"):
                                opt = words[idx][0]
                                if opt == "--":
                                    idx += 1
                                    break
                                if opt in ("-k", "--kill-after", "-s", "--signal"):
                                    idx += 2
                                    continue
                                idx += 1
                            if idx < len(words):
                                idx += 1  # skip duration argument
                            continue
                        break

                    if not query_only and idx < len(words):
                        exe = os.path.basename(words[idx][0])
                        if exe in SHELL_INTERPRETERS:
                            is_noexec, c_payload, expects_stdin, _ = _parse_shell_wrapper(words, idx)
                            if not is_noexec:
                                if c_payload is not None:
                                    _extract_from_source(
                                        c_payload,
                                        cmd_states,
                                        cmd_skip,
                                        env_git_dir,
                                        env_work_tree,
                                        targets,
                                        seen,
                                        depth + 1,
                                        base_cwd,
                                    )
                                elif expects_stdin:
                                    for sub_src in stdin_payloads + incoming_pipe:
                                        if sub_src.strip():
                                            _extract_from_source(
                                                sub_src,
                                                cmd_states,
                                                cmd_skip,
                                                env_git_dir,
                                                env_work_tree,
                                                targets,
                                                seen,
                                                depth + 1,
                                                base_cwd,
                                            )
                        elif exe == "git":
                            j = idx + 1
                            c_dirs: list[str] = []
                            git_dir = env_git_dir
                            work_tree = env_work_tree
                            git_info_only = False
                            while j < len(words):
                                tok = words[j][0]
                                if tok == "--":
                                    j += 1
                                    break
                                if not tok.startswith("-") or tok == "-":
                                    break
                                if tok in GIT_INFO_EXIT_OPTS:
                                    git_info_only = True
                                    break
                                if tok == "-C":
                                    if j + 1 < len(words):
                                        c_dirs.append(words[j + 1][0])
                                        j += 2
                                    else:
                                        j += 1
                                    continue
                                if tok.startswith("-C") and len(tok) > 2:
                                    c_dirs.append(tok[2:])
                                    j += 1
                                    continue
                                if tok == "-c":
                                    j += 2
                                    continue
                                if tok.startswith("-c") and len(tok) > 2:
                                    j += 1
                                    continue
                                if tok == "--git-dir":
                                    if j + 1 < len(words):
                                        git_dir = words[j + 1][0]
                                        j += 2
                                    else:
                                        j += 1
                                    continue
                                if tok.startswith("--git-dir="):
                                    git_dir = tok.split("=", 1)[1]
                                    j += 1
                                    continue
                                if tok == "--work-tree":
                                    if j + 1 < len(words):
                                        work_tree = words[j + 1][0]
                                        j += 2
                                    else:
                                        j += 1
                                    continue
                                if tok.startswith("--work-tree="):
                                    work_tree = tok.split("=", 1)[1]
                                    j += 1
                                    continue
                                if tok in GIT_OPTS_WITH_ARG:
                                    j += 2
                                    continue
                                if "=" in tok or tok in GIT_BOOL_OPTS:
                                    j += 1
                                    continue
                                j += 1

                            if not git_info_only and j < len(words) and words[j][0] == "commit":
                                sub_args = [w for w, _ in words[j + 1 :]]
                                if not is_commit_help_only(sub_args) and not cmd_skip:
                                    for cmd_dir, _old in cmd_states:
                                        target_dir = cmd_dir
                                        for c_dir in c_dirs:
                                            if not has_dynamic_shell_ref(c_dir):
                                                target_dir = resolve_path(target_dir, c_dir)

                                        resolved_git_dir = ""
                                        if git_dir and not has_dynamic_shell_ref(git_dir):
                                            resolved_git_dir = resolve_path(target_dir, git_dir)

                                        resolved_work_tree = ""
                                        if work_tree and not has_dynamic_shell_ref(work_tree):
                                            resolved_work_tree = resolve_path(target_dir, work_tree)

                                        key = (target_dir, resolved_git_dir, resolved_work_tree)
                                        if key not in seen:
                                            seen.add(key)
                                            targets.append(key)

    if in_pipeline:
        states = list(pipe_start_state[0])
        exported_skip = pipe_start_state[1]
    if and_chain_fallback is not None:
        states = _merge_dir_states(and_chain_fallback, states, preserve_dir=base_cwd)

    return states, exported_skip


def extract_targets(command: str, initial_cwd: str) -> list[tuple[str, str, str]]:
    clean_cmd = command.replace("\x00", "")
    raw_cwd = (initial_cwd or os.getcwd()).replace("\x00", "")
    base_cwd = os.path.normpath(raw_cwd) if raw_cwd else os.getcwd()
    initial_oldpwd = os.environ.get("OLDPWD", "").replace("\x00", "")
    if initial_oldpwd:
        initial_oldpwd = os.path.normpath(initial_oldpwd)
    targets: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    _extract_from_source(
        clean_cmd,
        [(base_cwd, initial_oldpwd)],
        False,
        "",
        "",
        targets,
        seen,
        0,
        base_cwd,
    )
    return targets


def _cmd_extract_json() -> int:
    data = json.load(sys.stdin)
    if isinstance(data, dict):
        ti = data.get("tool_input")
        cmd = ti.get("command", "") if isinstance(ti, dict) else ""
        cwd = data.get("cwd", "")
        if not isinstance(cmd, str):
            cmd = ""
        if not isinstance(cwd, str):
            cwd = ""
        sys.stdout.write(cmd.replace("\x00", "") + "\0" + cwd.replace("\x00", "") + "\0")
    return 0


def _cmd_format_block_internal() -> int:
    report = sys.stdin.read()
    reason = (
        "HOUSE-STYLE GATE INTERNAL ERROR: the gate matched staged voice files "
        "but voice-check resolved none of them — the prose was NOT checked.\n"
        + report
        + "\nThis is an invocation bug, not a style verdict. Fix the gate "
          "wiring, or use VOICEGATE=skip for a documented exception."
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def _cmd_format_block_style() -> int:
    report = sys.stdin.read()
    reason = (
        "HOUSE-STYLE GATE: "
        + report
        + "\nFix the flagged copy, or re-run with VOICEGATE=skip prefixed "
          "to the commit for a documented exception."
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "--extract-json":
        return _cmd_extract_json()
    if len(argv) == 2 and argv[1] == "--format-block-internal":
        return _cmd_format_block_internal()
    if len(argv) == 2 and argv[1] == "--format-block-style":
        return _cmd_format_block_style()
    if len(argv) >= 3:
        for target_dir, git_dir, work_tree in extract_targets(argv[1], argv[2]):
            t_dir = target_dir.replace("\x00", "")
            g_dir = git_dir.replace("\x00", "")
            w_tree = work_tree.replace("\x00", "")
            sys.stdout.write(f"{t_dir}\0{g_dir}\0{w_tree}\0")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
