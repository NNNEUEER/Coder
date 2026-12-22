"""Deterministic, conservative permission checks on original tool requests."""

import os
import re
import shlex
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from trae_agent.checkpoint.store import directory
from trae_agent.tools.base import ToolCall
from trae_agent.tools.run import WorkspaceRead

EDITOR = "str_replace_based_edit_tool"
FILES = {EDITOR: "path", "json_edit_tool": "file_path", "ckg": "path"}
SENSITIVE = {
    ".git",
    ".ssh",
    ".aws",
    ".azure",
    ".kube",
    ".gnupg",
    ".docker",
    ".npmrc",
    ".netrc",
    ".pypirc",
    ".gitconfig",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "trae_config.yaml",
    "trae_config.json",
    "trajectories",
    "shadow",
    "passwd",
    ".bashrc",
    ".profile",
    ".zshrc",
    "etc",
    "system32",
    ".config",
    ".github",
}


class Decision(StrEnum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    DENY = "DENY"


@dataclass(frozen=True)
class Risk:
    action: Decision
    reason: str
    target: str = ""
    read_only: bool = False
    inspection: WorkspaceRead | None = None


class Policy:
    def __init__(self, root, *, docker=None, external=(), state=None):
        self.root = Path(root).resolve()
        self.docker = docker
        self.external = set(external)
        self.state = Path(state or directory()).resolve()

    def check(self, call: ToolCall) -> Risk:
        name, args = call.name, call.arguments
        known = {*FILES, "bash", "task_done", "sequentialthinking"}
        if name not in known | self.external and name.lower().replace("_", "") in {
            key.lower().replace("_", "") for key in known | self.external
        }:
            return Risk(Decision.DENY, "Ambiguous tool alias. Use the exact registered name")
        if name in self.external:
            return Risk(Decision.ASK, "External MCP process. Effects cannot be verified.")
        if name in ("task_done", "sequentialthinking"):
            return Risk(Decision.ALLOW, "Internal operation")
        if name == "bash":
            return self.command(args.get("command"), args.get("restart"))
        if name not in FILES:
            return Risk(Decision.ASK, "Unknown or external tool")
        raw = args.get(FILES[name])
        if not isinstance(raw, str) or not raw or "\0" in raw:
            return Risk(Decision.DENY, "Invalid file path")
        op = args.get("operation" if name == "json_edit_tool" else "command")
        risk = self.file(raw, self.docker and name != "ckg")
        if risk.action != Decision.ALLOW:
            return risk
        if name == "ckg":
            return Risk(
                Decision.ASK, "Recursive source indexing and Git metadata access", risk.target
            )
        if op not in ("view", "create", "insert", "str_replace", "set", "add"):
            return Risk(Decision.ASK, "Removal or unknown file operation", risk.target)
        return Risk(Decision.ALLOW, "Workspace file", risk.target, op == "view")

    def file(self, raw, mounted=False):
        path = Path(raw)
        try:
            if mounted:
                if not self.docker.workspace_dir or not getattr(self.docker, "_is_managed", False):
                    return Risk(Decision.ASK, "Container mount cannot be verified", raw)
                if PurePosixPath(raw).is_relative_to("/workspace"):
                    path = self.root / PurePosixPath(raw).relative_to("/workspace")
                elif not path.is_absolute() or not path.is_relative_to(self.root):
                    return Risk(Decision.ASK, "Outside the container workspace", raw)
                if ".." in path.parts:
                    return Risk(Decision.ASK, "Container parent traversal", raw)
            if not path.is_absolute():
                path = self.root / path
            resolved = path.resolve()
            target = str(resolved)
            if resolved.is_relative_to(self.state):
                return Risk(Decision.DENY, "Private task database and lock files", target)
            if not resolved.is_relative_to(self.root):
                return Risk(Decision.ASK, "Outside the workspace", target)
            if mounted and any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
                return Risk(Decision.ASK, "Container symlink resolution may differ", target)
            if (
                resolved.exists()
                and not resolved.is_dir()
                and (not resolved.is_file() or resolved.stat().st_nlink > 1)
            ):
                return Risk(Decision.ASK, "Special file or hard link", target)
            for part in (*path.parts, *resolved.parts):
                part = part.lower().rstrip(" .")
                if (
                    part in SENSITIVE
                    or part.startswith(".env")
                    or part.endswith((".key", ".pem", ".pfx", ".p12", ".kdbx", ".crt"))
                    or any(
                        t in part for t in ("credential", "secret", "token", "password", "api_key")
                    )
                    or (os.name == "nt" and ":" in part[2:])
                ):
                    return Risk(
                        Decision.ASK, "Sensitive file, credential or system configuration", target
                    )
            return Risk(Decision.ALLOW, "Ordinary path", target)
        except (OSError, RuntimeError, ValueError):
            return Risk(Decision.DENY, "Cannot normalize file path", raw)

    def command(self, command, restart):
        if not isinstance(command, str) or not command or restart:
            return Risk(Decision.ASK, "Restart or unrecognized shell action")
        cmd = command.strip()
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
            for i, word in enumerate(tokens):
                if word.split("/")[-1] == "rm":
                    for item in tokens[i + 1 :]:
                        if item in {";", "&&", "||", "|", "&", ")"}:
                            break
                        if item in {"/", "/*", "~", "~/*", "$HOME", "$HOME/*"}:
                            return Risk(
                                Decision.DENY, "Forbidden removal of root or home directory"
                            )
        except ValueError:
            return Risk(Decision.ASK, "Unparseable shell command")
        # Never promote a compound command to ALLOW by inspecting just its prefix.
        if (
            re.search(r"(?i)(?:^|[;&|]\s*)(?:sudo\s+)?(?:/bin/)?rm\s+(?:-\S+\s+)+/(?:\*|\s|$)", cmd)
            or re.search(r"(?i)\b(?:mkfs(?:\.\w+)?|diskpart|format\s+[a-z]:)\b", cmd)
            or "\x00" in command
        ):
            return Risk(Decision.DENY, "Forbidden filesystem destruction")
        if self.docker:
            return Risk(Decision.ASK, "Container shell command")
        # Only this literal grammar can produce an inspection. No shell is used for it.
        if not re.fullmatch(r'[\w .,:/\\\-\t"]+', command):
            return Risk(Decision.ASK, "Expansion, redirection or compound shell command")
        parts = re.findall(r'"[^"]*"|[^\s"]+', cmd)
        if not parts or cmd.count('"') != 2 * sum(p.startswith('"') for p in parts):
            return Risk(Decision.ASK, "Unrecognized quoting")
        verb = parts[0]
        args = [p.strip('"') for p in parts[1:]]
        if verb == "echo" and args and " ".join(args).lower() not in {"on", "off"}:
            read = WorkspaceRead(verb, text=cmd[5:].strip('"'))
        elif verb == "pwd" and not args:
            read = WorkspaceRead(verb, (self.root,))
        elif verb in {"ls", "dir", "cat", "type", "head", "tail", "rg", "grep"}:
            flags = word = ""
            if os.name == "nt" and verb == "dir" and args and args[0].lower() == "/b":
                args.pop(0)
            while args and args[0].startswith("-"):
                option = args.pop(0)
                if (verb == "ls" and re.fullmatch("-[alh]+", option)) or (
                    verb in {"rg", "grep"} and re.fullmatch("-[inF]+", option)
                ):
                    flags += option[1:]
                else:
                    return Risk(Decision.ASK, "Shell flags require review")
            if verb in {"rg", "grep"}:
                if len(args) < 2 or not re.fullmatch(r"[\w ]+", args[0]):
                    return Risk(Decision.ASK, "Unbounded search or non-literal pattern")
                word = args.pop(0)
            if verb in {"ls", "dir"} and not args:
                args = ["."]
            if not args or any(not p or p.startswith(("-", "\\\\", "//")) for p in args):
                return Risk(Decision.ASK, "Unbounded or ambiguous file access")
            paths = []
            for raw in args:
                risk = self.file(raw)
                if risk.action != Decision.ALLOW:
                    return risk
                path = Path(risk.target)
                if verb in {"rg", "grep"} and not path.is_file():
                    return Risk(
                        Decision.ASK, "Recursive search may access credentials", risk.target
                    )
                paths.append(path)
            read = WorkspaceRead(verb, tuple(paths), flags, word)
        else:
            return Risk(
                Decision.ASK, "Shell command may modify files, permissions or system settings"
            )
        return Risk(
            Decision.ALLOW,
            "Literal workspace inspection",
            ", ".join(map(str, read.paths)),
            True,
            read,
        )
