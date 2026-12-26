from __future__ import annotations

import re
import shlex

_SHELL_METACHARACTERS = re.compile(r"[;&|`><$\r\n\x00()]")
_PYTHON_MODULES = {"pytest", "unittest", "py_compile", "compileall", "mypy"}
_PYTHON_EXECUTABLES = {"python", "python3", "py"}
_NODE_SUBCOMMANDS = {"--test", "--check"}
_NPM_SCRIPTS = {"test", "lint", "build", "typecheck"}
_READ_COMMANDS = {
    "get-childitem", "get-content", "select-string", "where", "dir", "ls", "cat", "rg", "findstr",
}
_GIT_SUBCOMMANDS = {"status", "diff", "log", "show", "rev-parse"}
_DANGEROUS_FLAGS = {"-c", "-e", "--eval", "--print", "-p"}
_GIT_DANGEROUS_FLAGS = {"--ext-diff", "--output", "--open-files-in-pager"}


def _program_name(raw: str) -> str:
    lowered = raw.strip().lower()
    if not lowered or "/" in lowered or "\\" in lowered:
        return ""
    if lowered.endswith(".exe"):
        lowered = lowered[:-4]
    return lowered


def _extra_args_safe(args: list[str], *, allow_paths: bool) -> bool:
    for arg in args:
        lowered = arg.strip().lower()
        if not lowered:
            continue
        if lowered in _DANGEROUS_FLAGS or lowered.startswith("--eval="):
            return False
        if lowered.startswith("-c=") or lowered.startswith("--eval"):
            return False
        if not allow_paths and not lowered.startswith("-"):
            return False
    return True


def safe_command(command: str) -> bool:
    """校验自动放行的命令白名单；禁止 shell 元字符，使用 argv 精确匹配。"""
    raw = str(command or "")
    if not raw.strip() or _SHELL_METACHARACTERS.search(raw):
        return False
    try:
        argv = shlex.split(raw, posix=True)
    except ValueError:
        return False
    if not argv:
        return False
    program = _program_name(argv[0])
    if not program:
        return False
    rest = argv[1:]

    if program in _PYTHON_EXECUTABLES:
        if len(rest) < 2 or rest[0] != "-m":
            return False
        module = rest[1].strip().lower()
        if module not in _PYTHON_MODULES:
            return False
        if not _extra_args_safe(rest[2:], allow_paths=True):
            return False
        for arg in rest[2:]:
            token = arg.strip().lower()
            if token in {"-c", "-e", "--eval"} or token.startswith(("--eval=", "-c=")):
                return False
        return True

    if program == "pytest":
        return _extra_args_safe(rest, allow_paths=True)

    if program == "node":
        if not rest or rest[0] not in _NODE_SUBCOMMANDS:
            return False
        if any(arg.startswith("-") for arg in rest[1:]):
            return False
        return all(arg.strip() for arg in rest)

    if program == "npm":
        if not rest:
            return False
        if rest[0] == "test":
            return _extra_args_safe(rest[1:], allow_paths=False)
        if rest[0] == "run" and len(rest) >= 2 and rest[1].lower() in _NPM_SCRIPTS:
            return _extra_args_safe(rest[2:], allow_paths=False)
        return False

    if program == "ruff":
        if not rest or rest[0] not in {"check", "format"}:
            return False
        if rest[0] == "format" and "--check" not in rest[1:]:
            return False
        return _extra_args_safe(rest[1:], allow_paths=True)

    if program == "git":
        if not rest or rest[0] not in _GIT_SUBCOMMANDS:
            return False
        args = rest[1:]
        for arg in args:
            lowered = arg.strip().lower()
            if any(lowered == bad or lowered.startswith(bad + "=")
                   for bad in _GIT_DANGEROUS_FLAGS):
                return False
        return True

    if program in _READ_COMMANDS:
        return True

    return False
