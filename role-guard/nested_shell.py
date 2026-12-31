"""Scripts carried as text by another shell, rewritten as POSIX text for the policy."""

from __future__ import annotations

import base64
import binascii
import re
import shlex
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

try:  # package import when loaded as a plugin
    from . import shell_parser as sh
except ImportError:  # pragma: no cover - plain-module import (tests)
    import shell_parser as sh

POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh"})
POWERSHELLS = frozenset({"powershell", "pwsh"})
MAX_DEPTH = 6

_POSIX_VALUE_OPTIONS = frozenset({"--rcfile", "--init-file"})
_CMD_RUN = re.compile(r"^//?[ckr](.*)$", re.I | re.S)
_CMD_FLAG = re.compile(r"^//?[a-z?](?::\S*)?$", re.I)
_CMD_VARIABLE = re.compile(r"%([A-Za-z_][A-Za-z0-9_]*)(?::[^%]*)?%")
_REDIRECT = re.compile(r">{1,2}(?:&[0-9])?")
_NUMBERED_REDIRECT = re.compile(r"[0-9*]>{1,2}(?:&[0-9])?")
_PS_ENV = re.compile(r"\$(?:env:([A-Za-z_][A-Za-z0-9_]*)|\{env:([A-Za-z_][A-Za-z0-9_]*)\})", re.I)
_PS_ENV_ASSIGN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}\+?(=?)(.*)$", re.S)
_PS_VARIABLE_ASSIGN = re.compile(r"^\$[A-Za-z_][\w:]*=(.*)$", re.S)
_PS_ENV_PATH = re.compile(r"^env:[\\/]*([A-Za-z_][A-Za-z0-9_]*)$", re.I)
_PS_SET_ENV = re.compile(r"SetEnvironmentVariable\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]", re.I)
_PS_IO_CALL = re.compile(
    r"\[(?:System\.)?IO\.(?:File|Directory)\]::(\w+)\(\s*(['\"])(.+?)\2(?:\s*,\s*(['\"])(.+?)\4)?", re.I
)
_PS_IO_WRITE = re.compile(r"^(?:write|append|delete|create|move|copy|replace|openwrite|set)", re.I)
_PS_IO_TWO_PATHS = re.compile(r"^(?:move|copy|replace)", re.I)
_PS_PARAMETER = re.compile(r"^-([A-Za-z]\w*)(?::(.*))?$", re.S)
_PS_VALUE_OPTIONS = (
    "executionpolicy",
    "inputformat",
    "outputformat",
    "windowstyle",
    "version",
    "configurationname",
    "configurationfile",
    "workingdirectory",
    "psconsolefile",
    "settingsfile",
    "custompipename",
    "encodedarguments",
)
_PS_VALUE_ALIASES = frozenset({"ep", "ex", "if", "of", "wd", "ea"})
_PS_SWITCHES = frozenset(
    {
        "append",
        "asbytestream",
        "confirm",
        "container",
        "debug",
        "force",
        "noclobber",
        "nonewline",
        "nonewwindow",
        "notypeinformation",
        "passthru",
        "recurse",
        "usebasicparsing",
        "verbose",
        "wait",
        "whatif",
    }
)
_PS_ALIASES = {
    "ac": "add-content",
    "clc": "clear-content",
    "cli": "clear-item",
    "copy": "copy-item",
    "cp": "copy-item",
    "cpi": "copy-item",
    "curl": "invoke-webrequest",
    "del": "remove-item",
    "epcsv": "export-csv",
    "erase": "remove-item",
    "iex": "invoke-expression",
    "irm": "invoke-restmethod",
    "iwr": "invoke-webrequest",
    "md": "new-item",
    "mi": "move-item",
    "mkdir": "new-item",
    "move": "move-item",
    "mv": "move-item",
    "ni": "new-item",
    "rd": "remove-item",
    "ren": "rename-item",
    "ri": "remove-item",
    "rm": "remove-item",
    "rmdir": "remove-item",
    "rni": "rename-item",
    "saps": "start-process",
    "sc": "set-content",
    "si": "set-item",
    "sp": "set-itemproperty",
    "start": "start-process",
    "tee": "tee-object",
    "wget": "invoke-webrequest",
}
_PS_PATH_WRITERS = frozenset(
    {
        "add-content",
        "clear-content",
        "clear-item",
        "export-clixml",
        "export-csv",
        "new-item",
        "out-file",
        "set-acl",
        "set-content",
        "set-item",
        "set-itemproperty",
        "start-transcript",
        "tee-object",
    }
)
_PS_OPTIONAL_WRITERS = {
    "invoke-webrequest": ("outfile",),
    "invoke-restmethod": ("outfile",),
    "start-bitstransfer": ("destination",),
    "expand-archive": ("destinationpath",),
    "compress-archive": ("destinationpath",),
}


class NestedShellError(ValueError):
    """A nested script exists but cannot be read, so it cannot be checked."""


@dataclass(frozen=True)
class _Word:
    text: str
    quoted: bool = False
    joined: bool = False


@dataclass
class _Command:
    words: list[_Word] = field(default_factory=list)
    redirects: list[str] = field(default_factory=list)


def nested_scripts(command: str, *, windows: bool = False) -> list[str]:
    """POSIX text of every script the command hands to another shell, one level deep."""
    found: list[str] = []
    for tokens in sh.commands(command, windows=windows):
        binary = sh.normalize_binary(tokens[0]).lower()
        rest = tokens[1:]
        scripts: Iterable[str] = ()
        if binary in POSIX_SHELLS:
            scripts = _posix_scripts(rest)
        elif binary == "eval":
            scripts = (" ".join(rest),)
        elif binary == "cmd":
            scripts = _cmd_scripts(rest)
        elif binary in POWERSHELLS:
            scripts = _powershell_scripts(rest)
        found.extend(script for script in scripts if script.strip() and script not in found)
    return found


def _posix_scripts(rest: Sequence[str]) -> list[str]:
    inline = False
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            index += 1
            break
        if token in _POSIX_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        if len(token) > 1 and token[0] in "-+":
            inline = inline or (token[0] == "-" and "c" in token[1:])
            index += 2 if token[-1] in "oO" else 1
            continue
        break
    return [rest[index]] if inline and index < len(rest) else []


def _cmd_scripts(rest: Sequence[str]) -> list[str]:
    for index, token in enumerate(rest):
        match = _CMD_RUN.match(token)
        if not match:
            continue
        tail = [match.group(1), *rest[index + 1 :]] if match.group(1) else list(rest[index + 1 :])
        if not tail:
            return []
        script = tail[0] if len(tail) == 1 else " ".join(_cmd_quote(item) for item in tail)
        scripts = [_translate_cmd(script)]
        if len(script) > 1 and script[0] == script[-1] == '"':
            scripts.append(_translate_cmd(script[1:-1]))
        return scripts
    return []


def _cmd_quote(token: str) -> str:
    return f'"{token}"' if re.search(r"\s", token) and '"' not in token else token


def _powershell_scripts(rest: Sequence[str]) -> list[str]:
    index = 0
    while index < len(rest):
        token = rest[index]
        name = token.lstrip("-/").lower()
        is_option = token[:1] == "-" or (token[:1] == "/" and "/" not in name)
        if not is_option or not name:
            return [_translate_powershell(" ".join(rest[index:]))] if name else []
        if name in {"cwa", "commandwithargs"} or "command".startswith(name):
            return [_translate_powershell(" ".join(rest[index + 1 :]))]
        if name == "ec" or "encodedcommand".startswith(name):
            return [_translate_powershell(_decode(rest[index + 1] if index + 1 < len(rest) else ""))]
        if "file".startswith(name):
            return []
        takes_value = name in _PS_VALUE_ALIASES or any(option.startswith(name) for option in _PS_VALUE_OPTIONS)
        index += 2 if takes_value else 1
    return []


def _decode(value: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode("utf-16-le")
    except (binascii.Error, ValueError) as exc:
        raise NestedShellError("-EncodedCommand is not readable base64 UTF-16 text") from exc


def _lex(script: str, *, powershell: bool) -> list[_Command]:
    commands: list[_Command] = [_Command()]
    escape = "`" if powershell else "^"
    separators = "|&\n(){};" if powershell else "|&\n()"
    blanks = " \t\r," if powershell else " \t\r,;"
    buffer: list[str] = []
    started = quoted = joined = redirecting = False

    def flush() -> None:
        nonlocal started, quoted, joined, redirecting
        if started:
            text = "".join(buffer)
            if redirecting:
                commands[-1].redirects.append(text)
                redirecting = False
            else:
                commands[-1].words.append(_Word(text, quoted, joined))
            joined = False
        buffer.clear()
        started = quoted = False

    index = 0
    while index < len(script):
        char = script[index]
        if char == escape and index + 1 < len(script):
            if script[index + 1] not in "\r\n":
                buffer.append(script[index + 1])
                started = True
            index += 2
            continue
        if char == '"' or (powershell and char == "'"):
            quoted = quoted or not started
            started = True
            index += 1
            while index < len(script):
                if script[index] == char:
                    if powershell and script[index + 1 : index + 2] == char:
                        buffer.append(char)
                        index += 2
                        continue
                    break
                if powershell and char == '"' and script[index] == "`" and index + 1 < len(script):
                    index += 1
                buffer.append(script[index])
                index += 1
            index += 1
            continue
        if char == "$" and powershell and script[index + 1 : index + 2] == "{":
            end = script.find("}", index)
            end = len(script) - 1 if end < 0 else end
            buffer.append(script[index : end + 1])
            started = True
            index = end + 1
            continue
        if char == "#" and powershell and not started:
            end = script.find("\n", index)
            index = len(script) if end < 0 else end
            continue
        redirect = (_REDIRECT if started else _NUMBERED_REDIRECT).match(script, index) or _REDIRECT.match(script, index)
        if redirect:
            flush()
            redirecting = "&" not in redirect.group(0)
            index = redirect.end()
            continue
        if char in separators:
            flush()
            joined = redirecting = False
            commands.append(_Command())
        elif char in blanks or (char == "<" and not powershell):
            flush()
            joined = powershell and (char == "," or joined)
        else:
            buffer.append(char)
            started = True
        index += 1
    flush()
    return [command for command in commands if command.words or command.redirects]


def _render(words: Sequence[str], redirects: Sequence[str] = ()) -> str:
    parts = [shlex.quote(word) for word in words]
    for target in redirects:
        sink = "/dev/null" if target.lower() in {"nul", "$null"} else target
        parts.extend((">", shlex.quote(sink)))
    return " ".join(parts)


def _sibling(path: str, name: str) -> str:
    cut = max(path.rfind("/"), path.rfind("\\"))
    return path[: cut + 1] + name


# ------------------------------------------------------------------------- cmd


def _translate_cmd(script: str) -> str:
    text = _CMD_VARIABLE.sub(lambda match: "${" + match.group(1).upper() + "}", script)
    lines: list[str] = []
    for command in _lex(text, powershell=False):
        words = _cmd_words(command.words)
        if words or command.redirects:
            lines.append(_render(words, command.redirects))
    return "\n".join(lines)


def _cmd_words(words: Sequence[_Word]) -> list[str]:
    items = list(words)
    if items and items[0].text.startswith("@"):
        items[0] = _Word(items[0].text[1:], items[0].quoted)
    while items:
        head = items[0].text.lower()
        if head in {"do", "else", "call", ""}:
            items = items[1:]
        elif head == "if":
            items = _after_cmd_condition(items[1:])
        elif head == "start":
            items = items[1:]
            if items and items[0].quoted:
                items = items[1:]
            while items and _CMD_FLAG.match(items[0].text):
                items = items[1:]
        else:
            break
    if not items:
        return []
    name = sh.normalize_binary(items[0].text).lower()
    operands = [item.text for item in items[1:] if item.quoted or not _CMD_FLAG.match(item.text)]
    if name in {"del", "erase", "rd", "rmdir"}:
        return ["rm", "-r", *(operands or ["."])]
    if name in {"md", "mkdir"}:
        return ["tee", *operands]
    if name == "mklink":
        return ["tee", *operands[:1]]
    if name in {"copy", "xcopy", "robocopy"}:
        return ["cp", *(operands[:2] if len(operands) > 1 else [*operands, "."])]
    if name == "move":
        return ["mv", *(operands[:2] if len(operands) > 1 else [*operands, "."])]
    if name in {"ren", "rename"} and len(operands) > 1:
        return ["mv", operands[0], _sibling(operands[0], operands[1])]
    if name == "type":
        return ["cat", *operands]
    if name == "set" and operands:
        variable, _, value = " ".join(operands).partition("=")
        return ["export", f"{variable.strip().upper()}={value}"]
    if name == "setx" and operands:
        return ["export", f"{operands[0].upper()}={' '.join(operands[1:])}"]
    return [item.text for item in items]


def _after_cmd_condition(items: list[_Word]) -> list[_Word]:
    while items and items[0].text.lower() in {"/i", "//i", "not"}:
        items = items[1:]
    if not items:
        return []
    if items[0].text.lower() in {"exist", "defined", "errorlevel"}:
        return items[2:]
    if len(items) > 1 and items[1].text.lower() in {"==", "equ", "neq", "lss", "leq", "gtr", "geq"}:
        return items[3:]
    return items[1:]


# ------------------------------------------------------------------ PowerShell


def _translate_powershell(script: str, depth: int = 0) -> str:
    if depth > MAX_DEPTH:
        raise NestedShellError("Invoke-Expression is nested too deeply")
    text = _PS_ENV.sub(lambda match: "${" + (match.group(1) or match.group(2)).upper() + "}", script)
    lines = [_render(["export", f"{match.group(1).upper()}="]) for match in _PS_SET_ENV.finditer(text)]
    for match in _PS_IO_CALL.finditer(text):
        paths = [match.group(3)]
        if match.group(5) and _PS_IO_TWO_PATHS.match(match.group(1)):
            paths.append(match.group(5))
        lines.append(_render(["tee" if _PS_IO_WRITE.match(match.group(1)) else "cat", *paths]))
        if len(paths) > 1:
            lines.append(_render(["cat", paths[0]]))
    for command in _lex(text, powershell=True):
        lines.extend(_powershell_lines(command, depth))
    return "\n".join(line for line in lines if line)


def _powershell_lines(command: _Command, depth: int) -> list[str]:
    words = list(command.words)
    if words and not words[0].quoted:
        environment = _PS_ENV_ASSIGN.match(words[0].text)
        follows = len(words) > 1 and words[1].text in {"=", "+="}
        if environment and (environment.group(2) or follows):
            return [_render(["export", f"{environment.group(1)}="], command.redirects)]
        variable = _PS_VARIABLE_ASSIGN.match(words[0].text)
        if variable:
            words[0] = _Word(variable.group(1))
        elif words[0].text.startswith("$") and follows:
            words = words[2:]
        if words and words[0].text in {".", ""}:
            words = words[1:]
    if not words:
        return [_render([], command.redirects)] if command.redirects else []

    name = words[0].text.lower()
    if "-" in name:
        name = name.rsplit("\\", 1)[-1]
    name = _PS_ALIASES.get(name, name)
    if name == "invoke-expression":
        parameters, positional = _parameters(words[1:])
        inner = _values(parameters, "command") or [item for group in positional for item in group]
        return [_translate_powershell(" ".join(inner), depth + 1), _render([], command.redirects)]
    translate = _cmdlet(name)
    if translate is None:
        return [_render([word.text for word in words], command.redirects)]
    parameters, positional = _parameters(words[1:])
    return [*translate(parameters, positional), _render([], command.redirects)]


_Parameters = dict[str, list[str]]
_Positional = list[list[str]]


def _parameters(words: Sequence[_Word]) -> tuple[_Parameters, _Positional]:
    named: _Parameters = {}
    positional: _Positional = []
    target: list[str] | None = None
    expects_value = False
    for word in words:
        match = None if word.quoted else _PS_PARAMETER.match(word.text)
        if match and not word.joined:
            name = match.group(1).lower()
            target = named.setdefault(name, [])
            expects_value = not any(switch.startswith(name) for switch in _PS_SWITCHES)
            if match.group(2):
                target.append(match.group(2))
                expects_value = False
        elif word.joined and target is not None:
            target.append(word.text)
        elif expects_value and target is not None:
            target.append(word.text)
            expects_value = False
        else:
            target = [word.text]
            positional.append(target)
    return named, positional


def _values(parameters: _Parameters, *names: str) -> list[str]:
    return [
        value
        for given, values in parameters.items()
        if any(name.startswith(given) for name in names)
        for value in values
    ]


def _cmdlet(name: str) -> Callable[[_Parameters, _Positional], list[str]] | None:
    if name == "remove-item":
        return _remove_item
    if name in {"copy-item", "move-item"}:
        binary = "cp" if name == "copy-item" else "mv"
        return lambda parameters, positional: _transfer(binary, parameters, positional)
    if name == "rename-item":
        return _rename_item
    if name in _PS_PATH_WRITERS:
        return _write_path
    if name in _PS_OPTIONAL_WRITERS:
        return lambda parameters, _positional: _write_named(_PS_OPTIONAL_WRITERS[name], parameters)
    if name == "start-process":
        return _start_process
    return None


def _sources(parameters: _Parameters, positional: _Positional) -> tuple[list[str], _Positional]:
    named = _values(parameters, "path", "literalpath", "filepath", "pspath", "lp")
    if named:
        return named, positional
    return (positional[0], positional[1:]) if positional else ([], [])


def _split_environment(paths: Iterable[str]) -> tuple[list[str], list[str]]:
    variables: list[str] = []
    files: list[str] = []
    for path in paths:
        match = _PS_ENV_PATH.match(path)
        if match:
            variables.append(match.group(1).upper())
        else:
            files.append(path)
    return variables, files


def _remove_item(parameters: _Parameters, positional: _Positional) -> list[str]:
    paths, _ = _sources(parameters, positional)
    variables, files = _split_environment(paths)
    lines = [_render(["unset", *variables])] if variables else []
    if files or not variables:
        lines.append(_render(["rm", "-r", *(files or ["."])]))
    return lines


def _transfer(binary: str, parameters: _Parameters, positional: _Positional) -> list[str]:
    paths, remaining = _sources(parameters, positional)
    destination = _values(parameters, "destination") or [item for group in remaining[:1] for item in group] or ["."]
    return [_render([binary, *(paths or ["."]), destination[0]])]


def _rename_item(parameters: _Parameters, positional: _Positional) -> list[str]:
    paths, remaining = _sources(parameters, positional)
    names = _values(parameters, "newname") or [item for group in remaining[:1] for item in group]
    source = paths[0] if paths else "."
    return [_render(["mv", source, _sibling(source, names[0]) if names else "."])]


def _write_path(parameters: _Parameters, positional: _Positional) -> list[str]:
    paths, _ = _sources(parameters, positional)
    names = _values(parameters, "name")
    if names:
        paths = [f"{path}/{name}" for path in (paths or ["."]) for name in names]
    variables, files = _split_environment(paths)
    lines = [_render(["export", *(f"{variable}=" for variable in variables)])] if variables else []
    if files or not variables:
        lines.append(_render(["tee", *(files or ["."])]))
    return lines


def _write_named(names: Sequence[str], parameters: _Parameters) -> list[str]:
    paths = _values(parameters, *names)
    return [_render(["tee", *paths])] if paths else []


def _start_process(parameters: _Parameters, positional: _Positional) -> list[str]:
    program, remaining = _sources(parameters, positional)
    arguments = _values(parameters, "argumentlist", "args") or [item for group in remaining for item in group]
    if not program:
        return []
    if len(arguments) == 1:
        arguments = arguments[0].split()
    return [_render([program[0], *arguments])]
