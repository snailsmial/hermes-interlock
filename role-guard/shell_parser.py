"""Quote-aware shell inspection used by the policy engine.

The point of this module is to *not* mistake a read for a write:

* ``cmd 2>&1`` and ``cmd >&2`` are fd duplication, not file writes.
* ``cmd >/dev/null`` and ``2>/dev/null`` are null sinks.
* ``sed -n 1,20p file`` reads; only ``sed -i`` (or ``--in-place``) writes.
* ``cp <control> /tmp/x`` writes to ``/tmp/x``; only the destination counts.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable

__all__ = [
    "strip_comments",
    "segments",
    "argv",
    "redirect_targets",
    "sed_inplace",
    "copy_destination",
    "write_targets",
    "recursive_delete_targets",
    "env_mutations",
    "commands",
    "strip_wrappers",
    "normalize_binary",
    "find_mutates",
    "sed_script_writes",
    "sed_script_write_targets",
]

_NULL_SINKS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/zero", "/dev/zero "})
_FD_DUP = re.compile(r"-|[0-9]+-?")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_COPY = frozenset({"cp", "mv", "install", "ln", "rsync", "tee", "truncate", "dd"})
_SED = frozenset({"sed", "gsed"})
_ENV_BUILTINS = frozenset({"export", "unset", "env", "setenv"})
_DELETE = frozenset({"rm", "rmdir", "unlink"})
_SHELL_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "for", "do", "done", "while", "until", "case", "esac", "select", "in"}
)
_TRAILING_KEYWORDS = frozenset({"fi", "done", "esac", "then", "do"})
_PUNCTUATION = frozenset({"(", ")", "{", "}", "!", ";;", "&", "|", "&&", "||"})
_WRAPPERS = frozenset(
    {"env", "command", "time", "exec", "nohup", "builtin", "sudo", "doas", "nice", "timeout", "gtimeout"}
)
_WRAPPER_VALUE_OPTIONS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-p",
            "--prompt",
            "-r",
            "--role",
            "-t",
            "--type",
            "-U",
            "--other-user",
            "-h",
            "--host",
            "-R",
            "--chroot",
            "-T",
            "--command-timeout",
        }
    ),
    "doas": frozenset({"-u", "-C"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "exec": frozenset({"-a"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "gtimeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "command": frozenset(),
    "nohup": frozenset(),
    "builtin": frozenset(),
}
_COPY_TARGET_DIR_BINARIES = frozenset({"cp", "mv", "install", "ln"})
_COPY_VALUE_OPTIONS = {
    "cp": frozenset({"-S", "--suffix"}),
    "mv": frozenset({"-S", "--suffix"}),
    "install": frozenset({"-m", "--mode", "-o", "--owner", "-g", "--group", "-S", "--suffix"}),
    "ln": frozenset({"-S", "--suffix"}),
    "rsync": frozenset({"-e", "--rsh", "--exclude", "--include", "--exclude-from", "--files-from"}),
    "truncate": frozenset({"-s", "--size", "-r", "--reference"}),
}


def _heredoc_spec(text: str, index: int) -> tuple[str, bool, int] | None:
    """Parse ``<<[-]WORD`` at ``index`` into ``(delimiter, strip_tabs, end)``."""
    if not text.startswith("<<", index) or text.startswith("<<<", index):
        return None
    j = index + 2
    strip_tabs = False
    if j < len(text) and text[j] == "-":
        strip_tabs = True
        j += 1
    while j < len(text) and text[j] in " \t":
        j += 1
    if j >= len(text):
        return None
    buf: list[str] = []
    quote = ""
    while j < len(text):
        ch = text[j]
        if quote:
            if quote == '"' and ch == "\\" and j + 1 < len(text):
                buf.append(text[j + 1])
                j += 2
                continue
            if ch == quote:
                quote = ""
                j += 1
                continue
            buf.append(ch)
            j += 1
            continue
        if ch in "\"'":
            quote = ch
            j += 1
            continue
        if ch == "\\" and j + 1 < len(text):
            buf.append(text[j + 1])
            j += 2
            continue
        if ch in " \t\n;&|()<>":
            break
        buf.append(ch)
        j += 1
    delimiter = "".join(buf)
    if not delimiter:
        return None
    return delimiter, strip_tabs, j


def _heredoc_bodies(text: str, position: int, pending: list[tuple[str, bool]]) -> tuple[list[str], int, bool]:
    """Read the bodies and terminators of ``pending`` starting at ``position``.

    Returns ``(bodies, end, complete)``. When a terminator is missing the caller must
    not discard the remaining lines: they are parsed as ordinary shell text instead.
    """
    origin = position
    bodies: list[str] = []
    for delimiter, strip_tabs in pending:
        lines: list[str] = []
        found = False
        while position < len(text):
            newline = text.find("\n", position)
            end = len(text) if newline == -1 else newline
            line = text[position:end]
            comparison = line.lstrip("\t") if strip_tabs else line
            position = len(text) if newline == -1 else newline + 1
            if comparison == delimiter:
                found = True
                break
            lines.append(line)
        bodies.append("\n".join(lines))
        if not found:
            return bodies, origin, False
    return bodies, position, True


_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh"})


def _segment_is_shell(segment: str) -> bool:
    """True when a simple command feeds its heredoc body to a shell interpreter."""
    tokens = strip_wrappers(argv(segment))
    return bool(tokens) and normalize_binary(tokens[0]) in _SHELL_INTERPRETERS


def _escaped_pair(text: str, index: int, quote: str) -> bool:
    """True when text[index] opens an escape sequence inside a quoting context."""
    ch = text[index]
    if ch != "\\" or index + 1 >= len(text):
        return False
    following = text[index + 1]
    if quote == "'":
        return False
    if quote == '"':
        return following in ('"', "\\", "$", "`", "\n")
    return following in " \t\n;&|<>()`\"'\\(){}"


class _ArithmeticMatcher:
    """Lazy single-pass matcher for ``((...))`` / ``$((...))`` spans."""

    def __init__(self, text: str, *, comments: bool = False, heredocs: bool = False) -> None:
        self._text = text
        self._comments = comments
        self._heredocs = heredocs
        self._close: dict[int, int] | None = None

    def _build(self) -> dict[int, int]:
        text = self._text
        n = len(text)
        close: dict[int, int] = {}
        stack: list[int] = []
        quote = ""
        quote_escapes = False
        word_start = True
        dollar_run = 0
        pending: list[tuple[str, bool]] = []
        i = 0
        while i < n:
            ch = text[i]
            if quote:
                if quote_escapes and ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                    quote_escapes = False
                i += 1
                continue
            if ch == "\\":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 2
                    continue
                i += 2 if i + 1 < n else 1
                word_start = False
                dollar_run = 0
                continue
            if ch in "\"'":
                quote = ch
                quote_escapes = ch == '"' or (ch == "'" and dollar_run % 2 == 1)
                word_start = False
                dollar_run = 0
                i += 1
                continue
            if self._heredocs and not stack and ch == "<" and i + 1 < n and text[i + 1] == "<":
                spec = _heredoc_spec(text, i)
                if spec is not None:
                    delimiter, strip_tabs, end = spec
                    pending.append((delimiter, strip_tabs))
                    word_start = False
                    dollar_run = 0
                    i = end
                    continue
            if ch == "\n":
                i += 1
                if pending:
                    _bodies, end, complete = _heredoc_bodies(text, i, pending)
                    pending.clear()
                    if complete:
                        i = end
                word_start = True
                dollar_run = 0
                continue
            if self._comments and ch == "#" and word_start:
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch == "(":
                stack.append(i)
            elif ch == ")" and stack:
                close[stack.pop()] = i
            word_start = ch in _WORD_START_SEPARATORS
            dollar_run = dollar_run + 1 if ch == "$" else 0
            i += 1
        return close

    def end(self, start: int) -> int | None:
        if self._close is None:
            self._close = self._build()
        close_index = self._close.get(start - 1)
        if close_index is None:
            return None
        if close_index + 1 < len(self._text) and self._text[close_index + 1] == ")":
            return close_index + 2
        return None


def strip_comments(text: str) -> str:
    """Drop ``#`` comments, keeping ``#`` inside quotes and mid-word ``#``."""
    out: list[str] = []
    arithmetic = _ArithmeticMatcher(text, comments=True, heredocs=True)
    quote = ""
    quote_escapes = False
    word_start = True
    dollar_run = 0
    pending: list[tuple[str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if quote_escapes and ch == "\\" and i + 1 < n:
                # upstream: inside `"..."` and `$'...'` a backslash escapes the
                # next character, so an escaped quote does not close the string
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
                quote_escapes = False
            i += 1
            continue
        if ch == "$" and text.startswith("$((", i):
            end = arithmetic.end(i + 3)
            if end is not None:
                out.append(text[i:end])
                word_start = False
                dollar_run = 0
                i = end
                continue
        if ch == "(" and text.startswith("((", i):
            end = arithmetic.end(i + 2)
            if end is not None:
                out.append(text[i:end])
                word_start = False
                dollar_run = 0
                i = end
                continue
        if ch == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                # upstream: the shell deletes backslash-newline before tokenizing,
                # so it neither starts nor ends a word
                out.append(ch)
                out.append("\n")
                i += 2
                continue
            # upstream: an unquoted backslash escapes only the next character,
            # which remains part of the current word
            out.append(ch)
            if i + 1 < n:
                out.append(text[i + 1])
                i += 2
            else:
                i += 1
            word_start = False
            dollar_run = 0
            continue
        if ch in "\"'":
            quote = ch
            # upstream: `$'...'` is ANSI-C quoting, where `\` escapes the next
            # character; `$$` is the shell PID, so a quote after it is a plain one
            quote_escapes = ch == '"' or (ch == "'" and dollar_run % 2 == 1)
            out.append(ch)
            word_start = False
            dollar_run = 0
            i += 1
            continue
        if ch == "<" and i + 1 < n and text[i + 1] == "<":
            spec = _heredoc_spec(text, i)
            if spec is not None:
                delimiter, strip_tabs, end = spec
                out.append(text[i:end])
                pending.append((delimiter, strip_tabs))
                word_start = False
                dollar_run = 0
                i = end
                continue
        if ch == "\n":
            out.append(ch)
            i += 1
            if pending:
                _bodies, end, complete = _heredoc_bodies(text, i, pending)
                pending.clear()
                if complete:
                    out.append(text[i:end])
                    i = end
            word_start = True
            dollar_run = 0
            continue
        if ch == "#" and word_start:
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        word_start = ch in _WORD_START_SEPARATORS
        dollar_run = dollar_run + 1 if ch == "$" else 0
        i += 1
    return "".join(out)


_WORD_START_SEPARATORS = frozenset(" \t\n;&|(")


def segments(text: str) -> list[str]:
    """Split a command line into simple commands on unquoted separators.

    An unescaped, unquoted ``>``/``<`` immediately before ``&`` marks a redirect
    (``2>&1``, ``>&2``, ``&>file``), so that ``&`` does not split. An escaped or
    quoted operator is a plain argument, so the ``&`` is a separator: ``echo \\>&
    git push`` still runs ``git push``. Heredoc bodies are data, never parsed as
    shell syntax.
    """
    clean = strip_comments(text)
    arithmetic = _ArithmeticMatcher(clean, comments=False, heredocs=True)
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    quote_escapes = False
    escaped = False
    redirect_before = False
    dollar_run = 0
    pending: list[tuple[str, bool]] = []
    line_shell = False
    i = 0
    while i < len(clean):
        ch = clean[i]
        if quote:
            buf.append(ch)
            if quote_escapes and ch == "\\" and i + 1 < len(clean):
                # upstream: inside `"..."` and `$'...'` a backslash escapes the
                # next character, so an escaped quote does not close the string
                buf.append(clean[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
                quote_escapes = False
            i += 1
            continue
        if escaped:
            buf.append(ch)
            escaped = False
            redirect_before = False
            dollar_run = 0
            i += 1
            continue
        if ch == "$" and clean.startswith("$((", i):
            end = arithmetic.end(i + 3)
            if end is not None:
                buf.append(clean[i:end])
                redirect_before = False
                dollar_run = 0
                i = end
                continue
        if ch == "(" and clean.startswith("((", i):
            end = arithmetic.end(i + 2)
            if end is not None:
                buf.append(clean[i:end])
                redirect_before = False
                dollar_run = 0
                i = end
                continue
        if ch == "\\":
            if i + 1 < len(clean) and clean[i + 1] == "\n":
                # Line continuation: the shell deletes `\<newline>` before
                # tokenizing, so the next line is part of the same command.
                i += 2
                continue
            buf.append(ch)
            escaped = True
            redirect_before = False
            dollar_run = 0
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            # upstream: `$'...'` is ANSI-C quoting, where `\` escapes the next
            # character; `$$` is the shell PID, so a quote after it is a plain one
            quote_escapes = ch == '"' or (ch == "'" and dollar_run % 2 == 1)
            buf.append(ch)
            redirect_before = False
            dollar_run = 0
            i += 1
            continue
        if ch == "<" and i + 1 < len(clean) and clean[i + 1] == "<":
            spec = _heredoc_spec(clean, i)
            if spec is not None:
                delimiter, strip_tabs, end = spec
                buf.append(clean[i:end])
                pending.append((delimiter, strip_tabs))
                redirect_before = False
                dollar_run = 0
                i = end
                continue
        if ch in "\n;|":
            parts.append("".join(buf))
            current = parts[-1]
            line_shell = line_shell or _segment_is_shell(current)
            buf = []
            redirect_before = False
            dollar_run = 0
            if ch == "\n":
                if pending:
                    bodies, end, complete = _heredoc_bodies(clean, i + 1, pending)
                    pending.clear()
                    if complete:
                        if line_shell:
                            for body in bodies:
                                if body.strip():
                                    parts.extend(segments(body))
                        i = end
                    else:
                        i += 1
                else:
                    i += 1
                line_shell = False
            else:
                i += 1
            continue
        if ch == "&":
            following = clean[i + 1] if i + 1 < len(clean) else ""
            if not redirect_before and following != ">":
                parts.append("".join(buf))
                line_shell = line_shell or _segment_is_shell(parts[-1])
                buf = []
            else:
                buf.append(ch)
            redirect_before = False
            dollar_run = 0
            i += 1
            continue
        redirect_before = ch in "<>"
        buf.append(ch)
        dollar_run = dollar_run + 1 if ch == "$" else 0
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def argv(segment: str) -> list[str]:
    """Tokenize one simple command; never raises."""
    try:
        return shlex.split(segment, comments=False, posix=True)
    except ValueError:
        return segment.split()


def normalize_binary(token: str) -> str:
    """Lower-case basename of an argv[0], with a Windows ``.exe`` suffix removed."""
    # platform: Windows and default macOS volumes run `GIT.EXE` and `Git` as `git`
    name = os.path.basename(token.replace("\\", "/")).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _strip_outer_parens(argv: list[str]) -> None:
    while argv:
        changed = False
        first = argv[0]
        while first.startswith("("):
            changed = True
            first = first[1:]
            if first:
                argv[0] = first
            else:
                argv.pop(0)
                break
        if not argv:
            return
        last = argv[-1]
        while last.endswith(")"):
            changed = True
            last = last[:-1]
            if last:
                argv[-1] = last
            else:
                argv.pop()
                break
        if not changed:
            return


def strip_wrappers(tokens: list[str] | tuple[str, ...]) -> list[str]:
    """Strip assignments, shell keywords, grouping and wrappers from one argv."""
    argv_list = list(tokens)
    while argv_list:
        _strip_outer_parens(argv_list)
        if not argv_list:
            break
        if argv_list[0] in _PUNCTUATION:
            argv_list.pop(0)
            continue
        if argv_list[-1] in _PUNCTUATION or argv_list[-1] in _TRAILING_KEYWORDS:
            argv_list.pop()
            continue
        if argv_list[0] in _SHELL_KEYWORDS:
            argv_list.pop(0)
            continue
        while argv_list and _ASSIGN.match(argv_list[0]):
            argv_list.pop(0)
        if not argv_list:
            break
        name = normalize_binary(argv_list[0])
        if name not in _WRAPPERS:
            break
        argv_list.pop(0)
        value_options = _WRAPPER_VALUE_OPTIONS.get(name, frozenset())
        while argv_list:
            token = argv_list[0]
            if token == "--":
                argv_list.pop(0)
                break
            if name == "env":
                if token == "--split-string":
                    payload = argv_list[1] if len(argv_list) > 1 else ""
                    argv_list = [*argv(payload), *argv_list[2:]]
                    continue
                if token.startswith("--split-string="):
                    payload = token.split("=", 1)[1]
                    argv_list = [*argv(payload), *argv_list[1:]]
                    continue
                if token.startswith("-") and not token.startswith("--"):
                    split_at = -1
                    for idx, flag in enumerate(token[1:], start=1):
                        if flag in ("u", "C"):
                            break
                        if flag == "S":
                            split_at = idx
                            break
                    if split_at != -1:
                        remainder = token[split_at + 1 :]
                        if remainder:
                            argv_list = [*argv(remainder), *argv_list[1:]]
                        else:
                            payload = argv_list[1] if len(argv_list) > 1 else ""
                            argv_list = [*argv(payload), *argv_list[2:]]
                        continue
            if token in value_options:
                argv_list = argv_list[2:]
                continue
            if name in {"env", "sudo", "doas"} and _ASSIGN.match(token):
                argv_list.pop(0)
                continue
            if token.startswith("-") and token != "-":
                argv_list.pop(0)
                continue
            break
        if name in {"timeout", "gtimeout"} and argv_list:
            argv_list.pop(0)
    return argv_list


def _literal_argv(segment: str) -> list[str]:
    """Tokenize one simple command with backslashes kept as path separators.

    Quote characters anywhere in a word are dropped and adjacent text is
    concatenated (CommandLineToArgvW-style) so mixed quoting such as
    ``"C:\\Users\\agent"\\.hermes`` stays one token. Unquoted redirect operators
    split into their own token.
    """
    tokens: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in segment:
        if ch in "\"'":
            if quote == ch:
                quote = ""
            elif not quote:
                quote = ch
            else:
                buf.append(ch)
            continue
        if quote:
            buf.append(ch)
            continue
        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            continue
        if ch in "<>":
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(ch)
            continue
        buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _read_target(text: str, start: int) -> tuple[str, int]:
    quote = ""
    quote_escapes = False
    dollar_run = 0
    buf: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if quote_escapes and ch == "\\" and i + 1 < len(text):
                following = text[i + 1]
                if following in (quote, "\\"):
                    buf.append(following)
                else:
                    buf.append(ch)
                    buf.append(following)
                i += 2
                continue
            if ch == quote:
                quote = ""
                quote_escapes = False
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(text):
            following = text[i + 1]
            if following in " \t\n;&|<>()`\"'\\":
                buf.append(following)
                i += 2
            else:
                buf.append(ch)
                i += 1
            quote_escapes = False
            dollar_run = 0
            continue
        if ch in "\"'":
            quote = ch
            quote_escapes = ch == '"' or (ch == "'" and dollar_run % 2 == 1)
            dollar_run = 0
            i += 1
            continue
        if ch in " \t\n;&|<>()`":
            break
        buf.append(ch)
        dollar_run = dollar_run + 1 if ch == "$" else 0
        i += 1
    return "".join(buf), i


_FAIL_CLOSED_TARGET_STARTS = "()`<>"


def _target_word(text: str, start: int) -> tuple[str, int]:
    """Read one redirect target word; fail closed on a metacharacter opener.

    ``_read_target`` keeps scanning for the next redirect after an fd duplication
    (``2>&1>file``), so it stops at ``<``, ``>``, ``(``, ``)`` and a backtick. A
    redirect whose target *starts* with one of those has no plain path word to
    check (``echo x >`echo path` `` or ``git diff > >(tee path)``), so report the
    raw text as an unknown write target instead of dropping it.
    """
    word, end = _read_target(text, start)
    if not word and end < len(text) and text[end] in _FAIL_CLOSED_TARGET_STARTS:
        stop = end
        while stop < len(text) and text[stop] not in " \t\n;&|":
            stop += 1
        return text[end:stop], stop
    return word, end


def redirect_targets(segment: str) -> list[str]:
    """Paths opened for writing by ``>``/``>>``/``&>`` (fd duplication excluded)."""
    targets: list[str] = []
    arithmetic = _ArithmeticMatcher(segment)
    i = 0
    quote = ""
    quote_escapes = False
    dollar_run = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote:
            if quote_escapes and ch == "\\" and i + 1 < n:
                if segment[i + 1] in (quote, "\\", "$", "`"):
                    i += 2
                else:
                    i += 1
                continue
            if ch == quote:
                quote = ""
                quote_escapes = False
            i += 1
            continue
        if ch == "$" and segment.startswith("$((", i):
            end = arithmetic.end(i + 3)
            if end is not None:
                i = end
                dollar_run = 0
                continue
        if ch == "(" and segment.startswith("((", i):
            end = arithmetic.end(i + 2)
            if end is not None:
                i = end
                dollar_run = 0
                continue
        if ch == "\\" and i + 1 < n:
            i += 2
            dollar_run = 0
            continue
        if ch in "\"'":
            quote = ch
            quote_escapes = ch == '"' or (ch == "'" and dollar_run % 2 == 1)
            dollar_run = 0
            i += 1
            continue
        if ch != ">":
            dollar_run = dollar_run + 1 if ch == "$" else 0
            i += 1
            continue
        dollar_run = 0
        j = i + 1
        if j < n and segment[j] == ">":
            j += 1
        if j < n and segment[j] == "&":
            # `>&2`, `2>&1` and `2>&-` duplicate/close an fd; any other word after
            # `>&` (`>& file`, `>&2x`) is bash's shorthand for `&>file`: a file write.
            j += 1
            while j < n and segment[j] in " \t":
                j += 1
            word, end = _target_word(segment, j)
            if word and not _FD_DUP.fullmatch(word) and word not in _NULL_SINKS:
                targets.append(word)
            i = max(end, j)
            continue
        if j < n and segment[j] == "|":
            j += 1
        while j < n and segment[j] in " \t":
            j += 1
        if j >= n:
            break
        target, i = _target_word(segment, j)
        if target and target not in _NULL_SINKS:
            targets.append(target)
    return targets


def sed_inplace(tokens: list[str]) -> bool:
    """True when a sed invocation edits in place, scanning options in any order."""
    if not tokens or normalize_binary(tokens[0]) not in _SED:
        return False
    rest = tokens[1:]
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--":
            return False
        if token in ("-e", "--expression", "-f", "--file"):
            i += 2
            continue
        if token.startswith(("--expression=", "--file=")):
            i += 1
            continue
        if token.startswith("--in-place"):
            return True
        if token.startswith("-") and not token.startswith("--") and len(token) > 2 and token[:2] in ("-e", "-f"):
            # attached script argument (`-es/a/b/`), not an option cluster
            i += 1
            continue
        if token.startswith("-") and not token.startswith("--") and "i" in token[1:]:
            return True
        i += 1
    return False


def _sed_operands(tokens: list[str]) -> tuple[list[str], list[str]]:
    rest = tokens[1:]
    scripts: list[str] = []
    positionals: list[str] = []
    has_script_option = False
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--":
            positionals.extend(rest[i + 1 :])
            break
        if token in ("-e", "--expression", "-f", "--file"):
            has_script_option = True
            if i + 1 < len(rest) and token in ("-e", "--expression"):
                scripts.append(rest[i + 1])
            i += 2
            continue
        if token.startswith("--expression="):
            has_script_option = True
            scripts.append(token.split("=", 1)[1])
            i += 1
            continue
        if token.startswith("--file="):
            has_script_option = True
            i += 1
            continue
        if token.startswith("-e") and not token.startswith("--") and len(token) > 2:
            has_script_option = True
            scripts.append(token[2:])
            i += 1
            continue
        if token.startswith("-f") and not token.startswith("--") and len(token) > 2:
            has_script_option = True
            i += 1
            continue
        if token in ("-i", "--in-place") or token.startswith("-i") or token.startswith("--in-place"):
            i += 1
            continue
        if token.startswith("-") and token != "-":
            i += 1
            continue
        positionals.append(token)
        i += 1
    if not has_script_option and positionals:
        scripts.append(positionals[0])
        files = positionals[1:]
    else:
        files = positionals
    return scripts, [item for item in files if item]


def _parse_sed_script(script: str) -> tuple[bool, list[str]]:
    writes = False
    targets: list[str] = []
    i = 0
    n = len(script)
    while i < n:
        while i < n and script[i] in " \t\n;":
            i += 1
        if i >= n:
            break
        after_comma = False
        while i < n:
            while i < n and script[i] in " \t":
                i += 1
            if after_comma and i < n and script[i] in "+~":
                cursor = i + 1
                while cursor < n and script[cursor] in " \t":
                    cursor += 1
                if cursor < n and script[cursor].isdigit():
                    i = cursor
                    while i < n and script[i].isdigit():
                        i += 1
                    after_comma = False
                    break
                break
            if i < n and script[i].isdigit():
                while i < n and (script[i].isdigit() or script[i] == "~"):
                    i += 1
            elif i < n and script[i] == "$":
                i += 1
            elif i < n and script[i] in "/\\":
                delimiter = script[i]
                if delimiter == "\\" and i + 1 < n:
                    delimiter = script[i + 1]
                    i += 2
                else:
                    i += 1
                while i < n:
                    if script[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if script[i] == delimiter:
                        i += 1
                        break
                    i += 1
            else:
                break
            if i < n and script[i] in "IM":
                while i < n and script[i] in "IM":
                    i += 1
            if not after_comma and i < n and script[i] == ",":
                i += 1
                after_comma = True
                continue
            break
        while i < n and script[i] in " \t":
            i += 1
        if i < n and script[i] == "!":
            i += 1
            while i < n and script[i] in " \t":
                i += 1
        if i >= n:
            break
        command = script[i]
        if command in "wW":
            writes = True
            newline = script.find("\n", i + 1)
            end = n if newline == -1 else newline
            target = script[i + 1 : end].strip(" \t\r")
            if target:
                targets.append(target)
            i = end + 1
            continue
        if command in "eE":
            writes = True
            newline = script.find("\n", i + 1)
            i = n if newline == -1 else newline + 1
            continue
        if command == "s":
            if i + 1 >= n:
                i += 1
                continue
            delimiter = script[i + 1]
            j = i + 2
            found = 0
            while j < n and found < 2:
                ch = script[j]
                if ch == "\\" and j + 1 < n:
                    j += 2
                    continue
                if ch == delimiter:
                    found += 1
                    j += 1
                    continue
                if ch == "\n":
                    break
                j += 1
            while j < n and script[j] not in "\n;":
                if script[j] in "wW":
                    writes = True
                    newline = script.find("\n", j + 1)
                    end = n if newline == -1 else newline
                    target = script[j + 1 : end].strip(" \t\r")
                    if target:
                        targets.append(target)
                    j = end
                    break
                if script[j] in "eE":
                    writes = True
                j += 1
            i = j + 1
            continue
        if command in "aic":
            newline = script.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if command in "{}":
            i += 1
            continue
        while i < n and script[i] not in "\n;":
            i += 1
        i += 1
    return writes, targets


def _sed_script_writes(script: str) -> bool:
    return _parse_sed_script(script)[0]


def sed_script_writes(tokens: list[str]) -> bool:
    """True when any sed script runs ``w``/``W``/``e``/``E`` or ``s///w``."""
    if not tokens or normalize_binary(tokens[0]) not in _SED:
        return False
    scripts, _files = _sed_operands(tokens)
    return any(_sed_script_writes(script) for script in scripts)


def sed_script_write_targets(tokens: list[str]) -> list[str]:
    """File targets written by sed ``w``/``W`` commands or ``s///w`` flags."""
    if not tokens or normalize_binary(tokens[0]) not in _SED:
        return []
    scripts, _files = _sed_operands(tokens)
    targets: list[str] = []
    for script in scripts:
        targets.extend(_parse_sed_script(script)[1])
    return targets


def find_mutates(tokens: list[str]) -> bool:
    """True when ``find`` carries an action that deletes, executes or writes a file."""
    if not tokens or normalize_binary(tokens[0]) != "find":
        return False
    for token in tokens[1:]:
        if token in {"-delete", "-fls"}:
            return True
        if token.startswith(("-fprint", "-exec", "-ok")):
            return True
    return False


def _non_option_operands(rest: list[str], value_options: frozenset[str] = frozenset()) -> list[str]:
    operands: list[str] = []
    i = 0
    after_separator = False
    while i < len(rest):
        token = rest[i]
        if after_separator:
            operands.append(token)
            i += 1
            continue
        if token == "--":
            after_separator = True
            i += 1
            continue
        if token in value_options:
            i += 2
            continue
        if token.startswith("-") and token != "-":
            i += 1
            continue
        operands.append(token)
        i += 1
    return operands


def _copy_operands(
    rest: list[str], value_options: frozenset[str], *, target_directory: bool = False
) -> tuple[list[str], str | None]:
    """Operands of cp/mv/install/ln/rsync with ``-t`` tracked separately.

    ``-t``/``--target-directory`` is only an option for tools that accept a
    target directory (``target_directory=True``); for rsync ``-t`` means "keep
    times" and must not consume the following source path. Value-taking options
    are recognised inside short-option clusters (``cp -vt DIR``).
    """
    operands: list[str] = []
    target_dir: str | None = None
    short_value = {
        opt[1] for opt in value_options if opt.startswith("-") and not opt.startswith("--") and len(opt) == 2
    }
    i = 0
    after_separator = False
    while i < len(rest):
        token = rest[i]
        if after_separator:
            operands.append(token)
            i += 1
            continue
        if token == "--":
            after_separator = True
            i += 1
            continue
        if token.startswith("--"):
            if target_directory and token == "--target-directory":
                if i + 1 < len(rest):
                    target_dir = rest[i + 1]
                i += 2
                continue
            if target_directory and token.startswith("--target-directory="):
                target_dir = token.split("=", 1)[1]
                i += 1
                continue
            if token in value_options:
                i += 2
                continue
            i += 1
            continue
        if token.startswith("-") and token != "-":
            consumed = False
            index = 1
            while index < len(token):
                ch = token[index]
                if target_directory and ch == "t":
                    remainder = token[index + 1 :]
                    if remainder:
                        target_dir = remainder
                    elif i + 1 < len(rest):
                        target_dir = rest[i + 1]
                        consumed = True
                    break
                if ch in short_value:
                    if not token[index + 1 :] and i + 1 < len(rest):
                        consumed = True
                    break
                index += 1
            i += 2 if consumed else 1
            continue
        operands.append(token)
        i += 1
    return operands, target_dir


def _directory_destinations(destination: str, sources: list[str]) -> list[str]:
    base = destination.rstrip("/\\")
    targets: list[str] = []
    for source in sources:
        name = os.path.basename(source.rstrip("/\\"))
        if name:
            targets.append((base or "/") + "/" + name)
    return targets or [destination]


def copy_destination(tokens: list[str], *, is_directory: Callable[[str], bool] | None = None) -> list[str]:
    """Destination operands of cp/mv/install/ln/rsync/tee/dd/truncate, one per source."""
    if not tokens:
        return []
    binary = normalize_binary(tokens[0])
    rest = tokens[1:]
    if binary == "tee":
        return [t for t in _non_option_operands(rest) if t and t not in _NULL_SINKS]
    if binary == "dd":
        return [t[3:] for t in rest if t.startswith("of=") and t[3:]]
    operands, target_dir = _copy_operands(
        rest,
        _COPY_VALUE_OPTIONS.get(binary, frozenset()),
        target_directory=binary in _COPY_TARGET_DIR_BINARIES,
    )
    if binary == "truncate":
        return operands
    if target_dir is not None:
        if not operands:
            return [target_dir]
        return _directory_destinations(target_dir, operands)
    if not operands:
        return []
    if len(operands) == 1:
        return operands[-1:]
    destination = operands[-1]
    sources = operands[:-1]
    check_dir = is_directory or os.path.isdir
    if destination.endswith(("/", "\\")) or check_dir(destination):
        return _directory_destinations(destination, sources)
    if len(sources) > 1:
        return [destination, *_directory_destinations(destination, sources)]
    return [destination]


def _sed_targets(tokens: list[str]) -> list[str]:
    _scripts, files = _sed_operands(tokens)
    return files


def _command_targets(tokens: list[str], is_directory: Callable[[str], bool] | None = None) -> list[str]:
    if not tokens:
        return []
    binary = normalize_binary(tokens[0])
    rest = tokens[1:]
    if binary == "mv":
        operands, target_dir = _copy_operands(rest, _COPY_VALUE_OPTIONS["mv"], target_directory=True)
        if target_dir is not None:
            targets = list(operands)
        else:
            targets = list(operands[:-1]) if len(operands) > 1 else []
        targets.extend(copy_destination(tokens, is_directory=is_directory))
        return targets
    if binary in _COPY:
        return copy_destination(tokens, is_directory=is_directory)
    if binary in _DELETE:
        return _non_option_operands(rest)
    if binary in _SED:
        targets = sed_script_write_targets(tokens)
        if sed_inplace(tokens):
            targets.extend(_sed_targets(tokens))
        return targets
    return []


def _segment_variants(segment: str, windows: bool) -> tuple[list[str], ...]:
    if windows:
        return argv(segment), _literal_argv(segment)
    return (argv(segment),)


def _dedupe(targets: list[str]) -> list[str]:
    result: list[str] = []
    for target in targets:
        if target and target not in _NULL_SINKS and target not in result:
            result.append(target)
    return result


def write_targets(text: str, *, windows: bool = False, is_directory: Callable[[str], bool] | None = None) -> list[str]:
    """Every path this command line may write to, across all simple commands."""
    targets: list[str] = []
    for segment in segments(text):
        targets.extend(redirect_targets(segment))
        for variant in _segment_variants(segment, windows):
            tokens = strip_wrappers(variant)
            if tokens:
                targets.extend(_command_targets(tokens, is_directory))
    return _dedupe(targets)


def _rm_recursive(tokens: list[str]) -> bool:
    for token in tokens[1:]:
        if token == "--":
            break
        if token == "--recursive":
            return True
        if token.startswith("-") and not token.startswith("--") and any(ch in "rR" for ch in token[1:]):
            return True
    return False


def recursive_delete_targets(text: str, *, windows: bool = False) -> list[str]:
    """Paths whose whole subtree a recursive delete or move may remove."""
    targets: list[str] = []
    for segment in segments(text):
        for variant in _segment_variants(segment, windows):
            tokens = strip_wrappers(variant)
            if not tokens:
                continue
            binary = normalize_binary(tokens[0])
            rest = tokens[1:]
            if binary == "rm" and _rm_recursive(tokens) or binary == "rmdir":
                targets.extend(_non_option_operands(rest))
            elif binary == "mv":
                operands, target_dir = _copy_operands(rest, _COPY_VALUE_OPTIONS["mv"], target_directory=True)
                if target_dir is not None:
                    targets.extend(operands)
                elif len(operands) > 1:
                    targets.extend(operands[:-1])
    return _dedupe(targets)


def env_mutations(segment: str) -> list[str]:
    """Environment variable names assigned, exported, or unset by this command."""
    tokens = argv(segment)
    names: list[str] = []
    i = 0
    while i < len(tokens):
        match = _ASSIGN.match(tokens[i])
        if not match:
            break
        names.append(match.group(1))
        i += 1
    if i >= len(tokens):
        return names
    binary = os.path.basename(tokens[i])
    rest = tokens[i + 1 :]
    if binary == "export":
        for token in rest:
            match = _ASSIGN.match(token)
            if match:
                names.append(match.group(1))
            elif _NAME.match(token):
                names.append(token)
    elif binary == "unset":
        names.extend(t for t in rest if _NAME.match(t))
    elif binary == "env":
        j = 0
        while j < len(rest):
            token = rest[j]
            if token in ("-u", "--unset") and j + 1 < len(rest):
                names.append(rest[j + 1])
                j += 2
                continue
            match = _ASSIGN.match(token)
            if match:
                names.append(match.group(1))
                j += 1
                continue
            if token.startswith("-"):
                j += 1
                continue
            break
    return names


def commands(text: str, *, windows: bool = False) -> list[list[str]]:
    """Every simple command in a command line, as normalized argv lists.

    With ``windows`` each segment is tokenized both the POSIX (Git Bash) way and
    the literal backslash-preserving way; checking both only tightens policy.
    """
    result: list[list[str]] = []
    for segment in segments(text):
        for tokens in _segment_variants(segment, windows):
            normalized = strip_wrappers(tokens)
            if normalized:
                result.append(normalized)
    return result
