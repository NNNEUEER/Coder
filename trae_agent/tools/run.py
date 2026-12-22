# Copyright (c) 2023 Anthropic
# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates.
# SPDX-License-Identifier: MIT
#
# This file has been modified by ByteDance Ltd. and/or its affiliates. on 13 June 2025
#
# Original file was released under MIT License, with the full license text
# available at https://github.com/anthropics/anthropic-quickstarts/blob/main/LICENSE
#
# This modified file is released under the same license.

"""Utility to run shell commands asynchronously with a timeout."""

import asyncio
import contextlib
import locale
import os
from dataclasses import dataclass
from pathlib import Path
from stat import filemode

from trae_agent.tools.base import ToolExecResult

TRUNCATED_MESSAGE: str = "<response clipped><NOTE>To save on context only part of this file has been shown to you. You should retry this tool after you have searched inside the file with `grep -n` in order to find the line numbers of what you are looking for.</NOTE>"
MAX_RESPONSE_LEN: int = 16000


def decode_shell_output(data: bytes) -> str:
    """Decode complete output lines from CMD and the programs it launches."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if os.name != "nt":
            return data.decode("utf-8", errors="replace")

    # A single command may mix native CMD output with UTF-8 from another tool.
    encodings = ("utf-8", "oem", locale.getencoding())
    text = []
    for line in data.splitlines(keepends=True):
        for encoding in encodings:
            try:
                text.append(line.decode(encoding))
                break
            except UnicodeDecodeError:
                continue
        else:
            text.append(line.decode("utf-8", errors="replace"))
    return "".join(text)


def maybe_truncate(content: str, truncate_after: int | None = MAX_RESPONSE_LEN):
    """Truncate content and append a notice if content exceeds the specified length."""
    return (
        content
        if not truncate_after or len(content) <= truncate_after
        else content[:truncate_after] + TRUNCATED_MESSAGE
    )


@dataclass(frozen=True)
class WorkspaceRead:
    """A small set of literal inspections, independent of shell cwd, PATH and aliases."""

    verb: str
    paths: tuple[Path, ...] = ()
    flags: str = ""
    text: str = ""

    def execute(self) -> ToolExecResult:
        if self.verb == "echo":
            return ToolExecResult(output=self.text)
        if self.verb == "pwd":
            return ToolExecResult(output=str(self.paths[0]))
        lines = []
        budget = 8 * 1024 * 1024
        for path in self.paths:
            if self.verb in ("ls", "dir"):
                if not path.exists():
                    raise FileNotFoundError(str(path))
                directory = path.is_dir()
                for child in sorted(path.iterdir()) if directory else [path]:
                    if directory and "a" not in self.flags and child.name.startswith("."):
                        continue
                    name = child.name
                    if "l" in self.flags:
                        stat = child.lstat()
                        name = f"{filemode(stat.st_mode)} {stat.st_size:>10} {name}"
                    lines.append(name)
                continue
            if not path.is_file():
                raise FileNotFoundError(f"Not a regular file: {path}")
            # Bound the input as well as the existing output limit, even for a growing file.
            with path.open("rb") as stream:
                data = stream.read(budget + 1)
            budget -= len(data)
            if budget < 0:
                return ToolExecResult(
                    error="Inspection exceeds 8 MiB. Narrow the input.", error_code=1
                )
            content = decode_shell_output(data)
            if self.verb in ("grep", "rg"):
                word = self.text.casefold() if "i" in self.flags else self.text
                for n, line in enumerate(content.splitlines(), 1):
                    if word in (line.casefold() if "i" in self.flags else line):
                        prefix = f"{path}:" if len(self.paths) > 1 else ""
                        lines.append(prefix + (f"{n}:" if "n" in self.flags else "") + line)
            elif self.verb in ("head", "tail"):
                lines.extend(
                    content.splitlines()[:10] if self.verb == "head" else content.splitlines()[-10:]
                )
            else:
                lines.append(content.removesuffix("\n").removesuffix("\r"))
        if self.verb in ("grep", "rg") and not lines:
            return ToolExecResult(output="", error="No matching lines", error_code=1)
        return ToolExecResult(output=maybe_truncate("\n".join(lines)))


async def run(
    cmd: str,
    timeout: float | None = 120.0,  # seconds
    truncate_after: int | None = MAX_RESPONSE_LEN,
):
    """Run a shell command asynchronously with a timeout."""
    process = await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        return (
            process.returncode or 0,
            maybe_truncate(decode_shell_output(stdout), truncate_after=truncate_after),
            maybe_truncate(decode_shell_output(stderr), truncate_after=truncate_after),
        )
    except asyncio.TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise TimeoutError(f"Command '{cmd}' timed out after {timeout} seconds") from exc
