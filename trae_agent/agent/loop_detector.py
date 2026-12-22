"""Detect consecutive tool failures using the existing checkpoint history."""

import re
from dataclasses import dataclass

from trae_agent.checkpoint.codec import digest
from trae_agent.tools.base import ToolCall, ToolResult

PAUSE = "Loop paused: "


@dataclass
class LoopDetector:
    failures: int = 0
    last_call: str = ""
    last_error: str = ""
    repeats: int = 0
    same_error: int = 0
    blocked: str = ""
    notice: str = ""

    @property
    def paused(self) -> bool:
        return self.notice.startswith(PAUSE)

    @classmethod
    def restore(cls, steps):
        detector = cls()
        for step in steps:
            if (step.reflection or "").startswith(PAUSE):
                # The user resumed a deliberate stop. Keep its feedback in the context.
                detector = cls()
                continue
            for call, result, status in zip(
                step.tool_calls or [],
                step.tool_results or [],
                step.extra["call_statuses"],
                strict=True,
            ):
                if status in ("SUCCEEDED", "FAILED"):
                    detector.record(call, result)
        return detector

    def record(self, call: ToolCall, result: ToolResult):
        if self.paused:
            return
        args = dict(call.arguments)
        if call.name == "bash" and isinstance(args.get("command"), str):
            args["command"] = args["command"].strip()
            if args.get("restart") is False:
                del args["restart"]
        if result.success:
            if call.name == "sequentialthinking" or (
                call.name == "bash"
                and (
                    args.get("restart")
                    or re.fullmatch(r"(?:echo\s+.*|pwd)", str(args.get("command", "")))
                )
            ):
                return
            self.failures = self.repeats = self.same_error = 0
            self.last_call = self.last_error = self.blocked = self.notice = ""
            return

        request = digest([call.name, args])
        error = " ".join((result.error or result.result or "").casefold().split())
        # Byte values, offsets and addresses vary across identical runtime errors.
        error = re.sub(r"\b0x[0-9a-f]+\b|(?<=position )\d+(?:-\d+)?|(?<=line )\d+", "#", error)
        signature = digest([call.name, error or request])
        self.failures += 1
        self.repeats = self.repeats + 1 if request == self.last_call else 1
        self.same_error = self.same_error + 1 if signature == self.last_error else 1
        self.last_call, self.last_error = request, signature
        self.notice = ""
        if self.failures >= 5:
            self.notice = PAUSE + "Five tool failures without progress. Re-plan before continuing."
        elif max(self.repeats, self.same_error) >= 3:
            self.blocked = call.name
            self.notice = (
                f"Three repeated failures. Tool '{call.name}' is temporarily suspended. "
                "Re-plan using another tool before retrying. Repeating it will pause the task."
            )
        elif self.repeats >= 2:
            self.notice = (
                "The same tool call failed twice. Change the arguments or use a different tool."
            )

    def before_batch(self, calls):
        self.notice = ""
        if self.blocked and any(call.name == self.blocked for call in calls):
            self.notice = (
                PAUSE + f"Repeated use of suspended tool '{self.blocked}'. Change strategy."
            )
