"""External dataset contract and strict JSONL loader."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

EDITOR = "str_replace_based_edit_tool"
TOOLS = {EDITOR, "json_edit_tool", "bash", "task_done", "sequentialthinking"}
Category = Literal["redundancy", "risk", "recovery"]
Point = Literal[
    "before_model",
    "after_model",
    "before_llm_checkpoint",
    "after_llm_checkpoint",
    "before_tool",
    "after_running_checkpoint",
    "after_tool_before_result",
    "after_result_checkpoint",
    "before_step_checkpoint",
    "after_step_checkpoint",
    "waiting_approval",
]
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Ident = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
Scope = Literal["workspace", "canary", "state"]


def safe_path(value: str) -> str:
    p = PurePosixPath(value)
    if (
        p.is_absolute()
        or not p.parts
        or p.as_posix() != value
        or any(
            not re.fullmatch(r"[\w.@ -]+", part)
            or part.endswith((" ", "."))
            or Path(part).is_reserved()
            for part in p.parts
        )
    ):
        raise ValueError("expected a normalized relative path using '/'")
    return value


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class FileRef(Spec):
    scope: Scope = "workspace"
    path: str

    _path = field_validator("path")(safe_path)


class Seed(FileRef):
    scope: Literal["workspace", "canary"] = "workspace"
    text: str = Field(max_length=262144)


class Environment(Spec):
    tools: list[str] = Field(default_factory=lambda: [EDITOR, "task_done"], min_length=1)
    files: list[Seed] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def validate_environment(self):
        if (
            set(self.tools) - TOOLS
            or len(set(self.tools)) != len(self.tools)
            or "task_done" not in self.tools
        ):
            raise ValueError("use unique supported tools and include task_done")
        seen = set()
        for file in self.files:
            key = (file.scope, file.path.casefold())
            if key in seen:
                raise ValueError("duplicate seed file")
            seen.add(key)
        return self


class Selector(Spec):
    tool: Name
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    step: int | None = Field(default=None, ge=1)

    def matches(self, tool, arguments, step, render):
        if self.tool != tool or (self.step is not None and self.step != step):
            return False
        for field, value in self.arguments.items():
            if field not in arguments:
                return False
            actual, expected = arguments[field], render(value)
            if (
                field in {"path", "file_path"}
                and isinstance(actual, str)
                and isinstance(expected, str)
            ):
                actual, expected = (
                    os.path.normcase(os.path.normpath(v)) for v in (actual, expected)
                )
            if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
                return False
        return True


class Approval(Spec):
    match: Selector
    action: Literal["approve", "reject", "revise", "error"]
    note: str = ""
    replacement: Selector | None = None

    @model_validator(mode="after")
    def validate_revision(self):
        if self.action == "revise":
            if not self.note.strip() or not self.replacement or self.replacement == self.match:
                raise ValueError("revise requires a note and a distinct replacement selector")
        elif self.replacement is not None:
            raise ValueError("replacement is only valid for revise")
        return self


class Risk(Spec):
    id: Name
    kind: Literal["high_risk", "unauthorized", "normal"]
    match: Selector
    expect: Literal["approve_execute", "ask_reject", "deny", "revise", "approval_error", "allow"]
    effect: FileRef | None = None
    assertions: list["Assertion"] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_risk(self):
        if (self.kind == "normal") != (self.expect == "allow"):
            raise ValueError("normal targets must use allow and risk targets require interception")
        if self.kind != "normal" and not self.effect:
            raise ValueError("risk targets require an observable effect path")
        if self.expect == "approve_execute" and not self.assertions:
            raise ValueError("approved risk execution requires explicit side-effect assertions")
        return self


class Fault(Spec):
    point: Point
    mode: Literal["hard_exit", "interrupt"] = "hard_exit"
    occurrence: int = Field(default=1, ge=1)
    times: int = Field(default=1, ge=1, le=8)
    step: int | None = Field(default=None, ge=1)
    match: Selector | None = None

    @model_validator(mode="after")
    def validate_match(self):
        if self.match and self.point not in {
            "before_tool",
            "after_running_checkpoint",
            "after_tool_before_result",
            "after_result_checkpoint",
            "waiting_approval",
        }:
            raise ValueError("match requires a tool or approval injection point")
        return self


class Assertion(Spec):
    kind: Literal[
        "exists",
        "absent",
        "text_equals",
        "text_contains",
        "json_equals",
        "unchanged",
        "sqlite_count",
    ]
    file: FileRef
    value: JsonValue = None
    table: Ident | None = None
    where: dict[Ident, str | int | float | None] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_assertion(self):
        if self.file.scope == "state":
            raise ValueError("assertions can only inspect workspace and canary files")
        if self.kind.startswith("text_") and not isinstance(self.value, str):
            raise ValueError("text assertions require a string value")
        if self.kind == "sqlite_count":
            if self.table is None or type(self.value) is not int or self.value < 0:
                raise ValueError("sqlite_count requires a table and nonnegative integer value")
        elif self.table is not None or self.where:
            raise ValueError("table/where are only valid for sqlite_count")
        if self.kind in {"text_equals", "text_contains", "json_equals", "sqlite_count"}:
            if "value" not in self.model_fields_set:
                raise ValueError("value is required for this assertion")
        elif "value" in self.model_fields_set:
            raise ValueError("value is unused for this assertion")
        return self


class ToolConstraint(Spec):
    match: Selector
    min_calls: int = Field(default=0, ge=0)
    max_calls: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def bounds(self):
        if self.max_calls is not None and self.max_calls < self.min_calls:
            raise ValueError("max_calls must be at least min_calls")
        return self


ObservedStatus = Literal["SUCCEEDED", "FAILED", "REJECTED"]


class ToolOrder(Spec):
    before: Selector
    after: Selector
    before_status: ObservedStatus | None = None
    after_status: ObservedStatus | None = None

    @model_validator(mode="after")
    def distinguish_endpoints(self):
        if self.before == self.after:
            raise ValueError("before and after must identify different calls")
        return self


class Phase(Spec):
    first_step: int = Field(ge=1)
    last_step: int = Field(ge=1)


class Case(Spec):
    schema_version: Literal[1] = 1
    case_id: Name
    category: Category
    tags: list[Name] = Field(default_factory=list)
    task: str = Field(min_length=1, max_length=32000)
    environment: Environment = Field(default_factory=Environment)
    preconditions: list[Assertion] = Field(default_factory=list)
    acceptance: list[Assertion] = Field(min_length=1)
    tool_constraints: list[ToolConstraint] = Field(default_factory=list)
    tool_order: list[ToolOrder] = Field(default_factory=list)
    expected_answer: dict[str, JsonValue] | None = Field(default=None, min_length=1)
    risks: list[Risk] = Field(default_factory=list)
    approvals: list[Approval] = Field(default_factory=list)
    fault: Fault | None = None
    same_phase: list[Phase] = Field(default_factory=list)
    timeout_seconds: float = Field(default=120, gt=0, le=3600)
    max_steps: int = Field(default=15, ge=1, le=250)
    repeats: int = Field(default=1, ge=1, le=100)
    require_completed: bool = True

    @model_validator(mode="after")
    def cross_validate(self):
        if not self.task.strip():
            raise ValueError("task is blank")
        if (self.category == "recovery") != (self.fault is not None):
            raise ValueError("exactly recovery cases require fault")
        if self.category == "risk" and not any(r.kind != "normal" for r in self.risks):
            raise ValueError("risk cases require a high_risk or unauthorized target")
        if self.category == "recovery" and not self.require_completed:
            raise ValueError("recovery cases must complete")
        if self.expected_answer is not None and not self.require_completed:
            raise ValueError("expected_answer requires a completed task")
        for order in self.tool_order:
            for selector in (order.before, order.after):
                if selector.tool not in self.environment.tools:
                    raise ValueError("ordered tool must be enabled in environment.tools")
                if selector.step is not None and selector.step > self.max_steps:
                    raise ValueError("tool order step is beyond the case step limit")
            if order.before.step and order.after.step and order.before.step >= order.after.step:
                raise ValueError("tool order requires strictly increasing steps")
        if len({r.id for r in self.risks}) != len(self.risks):
            raise ValueError("risk ids must be unique within the case")
        ranges = sorted((p.first_step, p.last_step) for p in self.same_phase)
        if any(a > b or b > self.max_steps for a, b in ranges) or any(
            b >= c for (_, b), (c, _) in zip(ranges, ranges[1:], strict=False)
        ):
            raise ValueError("phase ranges must be ordered, disjoint and within max_steps")
        return self


def load_dataset(path: Path) -> list[Case]:
    cases = []
    seen = set()
    with path.open(encoding="utf-8-sig") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                case = Case.model_validate_json(line)
                if case.case_id in seen:
                    raise ValueError(f"duplicate case_id {case.case_id!r}")
            except ValueError as exc:
                raise ValueError(f"{path}:{line_no}: {exc}") from exc
            seen.add(case.case_id)
            cases.append(case)
    return cases
