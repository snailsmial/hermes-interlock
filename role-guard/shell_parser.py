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

__all__ = [
    "strip_comments",
    "segments",
    "argv",
    "redirect_targets",
    "sed_inplace",
    "copy_destination",
    "write_targets",
    "env_mutations",
    "commands",
]

_NULL_SINKS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/zero", "/dev/zero "})
_FD_DUP = re.compile(r"-|[0-9]+-?")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_COPY = frozenset({"cp", "mv", "install", "ln", "rsync", "tee", "truncate", "dd"})
_SED = frozenset({"sed", "gsed"})
_ENV_BUILTINS = frozenset({"export", "unset", "env", "setenv"})


_WORD_START_SEPARATORS = frozenset(" \t\n;&|(")


def strip_comments(text: str) -> str:
    """Drop ``#`` comments, keeping ``#`` inside quotes and mid-word ``#``."""
    out: list[str] = []
    quote = ""
    quote_escapes = False
    word_start = True
    dollar_run = 0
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
        if ch == "#" and word_start:
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        word_start = ch in _WORD_START_SEPARATORS
        dollar_run = dollar_run + 1 if ch == "$" else 0
        i += 1
    return "".join(out)


def segments(text: str) -> list[str]:
    """Split a command line into simple commands on unquoted separators.

    An unescaped, unquoted ``>``/``<`` immediately before ``&`` marks a redirect
    (``2>&1``, ``>&2``, ``&>file``), so that ``&`` does not split. An escaped or
    quoted operator is a plain argument, so the ``&`` is a separator: ``echo \\>&
    git push`` still runs ``git push``.
    """
    clean = strip_comments(text)
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    quote_escapes = False
    escaped = False
    redirect_before = False
    dollar_run = 0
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
        if ch in "\n;|":
            parts.append("".join(buf))
            buf = []
            redirect_before = False
            dollar_run = 0
            i += 1
            continue
        if ch == "&":
            following = clean[i + 1] if i + 1 < len(clean) else ""
            if not redirect_before and following != ">":
                parts.append("".join(buf))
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
    buf: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            i += 1
            continue
        if ch in " \t\n;&|<>()`":
            break
        buf.append(ch)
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
    i = 0
    quote = ""
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            i += 1
            continue
        if ch != ">":
            i += 1
            continue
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
    """True when a sed invocation edits in place."""
    if not tokens or os.path.basename(tokens[0]) not in _SED:
        return False
    for token in tokens[1:]:
        if token == "--":
            return False
        if token.startswith("--in-place"):
            return True
        if token.startswith("-") and not token.startswith("--") and "i" in token[1:]:
            return True
        if not token.startswith("-"):
            break
    return False


def copy_destination(tokens: list[str]) -> list[str]:
    """Destination operands of cp/mv/install/ln/rsync/tee (honours -t/--target-directory)."""
    if not tokens:
        return []
    rest = tokens[1:]
    for idx, token in enumerate(rest):
        if token in ("-t", "--target-directory"):
            return rest[idx + 1 : idx + 2]
        if token.startswith("--target-directory="):
            return [token.split("=", 1)[1]]
        if token.startswith("-t") and not token.startswith("--") and len(token) > 2:
            return [token[2:]]
    operands = [t for t in rest if not t.startswith("-")]
    return operands[-1:]


def write_targets(segment: str) -> list[str]:
    """Every path this simple command may write to."""
    targets = list(redirect_targets(segment))
    tokens = argv(segment)
    if not tokens:
        return targets
    binary = os.path.basename(tokens[0])
    if binary in _COPY:
        targets.extend(copy_destination(tokens))
    elif binary in _SED and sed_inplace(tokens):
        operands = [t for t in tokens[1:] if not t.startswith("-") and t not in ("-e", "-f")]
        targets.extend(operands[-1:])
    return [t for t in targets if t]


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
    """Every simple command in a command line, as argv lists.

    With ``windows`` each segment is tokenized both the POSIX (Git Bash) way and
    the literal backslash-preserving way; checking both only tightens policy.
    """
    result: list[list[str]] = []
    for seg in segments(text):
        variants = (argv(seg), _literal_argv(seg)) if windows else (argv(seg),)
        result.extend(tokens for tokens in variants if tokens)
    return result
