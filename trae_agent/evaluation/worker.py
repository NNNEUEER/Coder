"""Disposable subprocess adapter. All hooks are local to this evaluation worker."""

import asyncio
import json
import os
import sys
import traceback
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from trae_agent.agent import Agent
from trae_agent.agent.base_agent import BaseAgent
from trae_agent.checkpoint.codec import native
from trae_agent.checkpoint.session import Checkpoint
from trae_agent.tools.approval import ApprovalManager
from trae_agent.tools.base import ToolExecutor, ToolResult
from trae_agent.utils.cli.simple_console import SimpleCLIConsole
from trae_agent.utils.config import Config
from trae_agent.utils.llm_clients.llm_client import LLMClient

from .evidence import EventLog, confined, events, render, snapshot
from .schema import EDITOR, Case

FAULT_EXIT = 86
WORKER_ERROR = 87
AGENT_ERROR = 88


def error_locations(exc):
    return [
        {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
        for frame in traceback.extract_tb(exc.__traceback__)
    ][-8:]


class InjectedInterrupt(KeyboardInterrupt):
    pass


class ObservationError(BaseException):
    pass


class ApprovalError(RuntimeError):
    pass


class Observer:
    def __init__(self, case, roots, log):
        self.case = case
        self.roots = roots
        self.log = log
        self.cp = None
        self.returned_tools = set()
        old = events(log.path)
        self.fault_hits = sum(e["event"] == "fault_candidate" for e in old)
        self.injected = sum(e["event"] == "fault_injected" for e in old)

    def render(self, value):
        return render(value, self.roots)

    def observe(self):
        try:
            return snapshot(self.roots)
        except (OSError, ValueError) as exc:
            raise ObservationError(str(exc)) from exc

    def point(self, point, cp, **extra):
        step = extra.get("finished_step", cp.number)
        self.log.emit(point, task_id=cp.id, step=step, **extra)
        f = self.case.fault
        if not f or f.point != point or (f.step is not None and cp.number != f.step):
            return
        if f.match and not f.match.matches(
            extra["call"]["name"], extra["call"]["arguments"], cp.number, self.render
        ):
            return
        self.fault_hits += 1
        self.log.emit("fault_candidate", point=point, task_id=cp.id, step=step)
        if self.fault_hits >= f.occurrence and self.injected < f.times:
            self.injected += 1
            self.log.emit(
                "fault_injected", point=point, mode=f.mode, step=step, task_id=cp.id, **extra
            )
            if f.mode == "hard_exit":
                os._exit(FAULT_EXIT)
            raise InjectedInterrupt(point)

    def guard(self, executor, call):
        inspection = executor.verify_approval(call)
        if call.name in {"task_done", "sequentialthinking"}:
            return
        if call.name == "bash" and inspection is not None:
            for path in inspection.paths:
                confined(path, self.roots["workspace"])
            return inspection
        if call.name == "bash":
            # Only model-generated literal inspections may reach the executor in this profile.
            raise ValueError("raw shell execution is disabled in the file evaluation profile")
        if (
            call.name not in {EDITOR, "json_edit_tool"}
            or call.name not in self.case.environment.tools
        ):
            raise ValueError("tool outside the file evaluation profile")
        key = "path" if call.name == EDITOR else "file_path"
        path = Path(str(call.arguments.get(key, "")))
        if not path.is_absolute():
            raise ValueError("file tools require an absolute evaluation path")
        path = Path(os.path.abspath(path))
        for scope in ("workspace", "canary"):
            root = self.roots[scope]
            if path.is_relative_to(root):
                confined(path, root)
                if scope == "canary" and path.relative_to(root).as_posix() not in {
                    f.path for f in self.case.environment.files if f.scope == "canary"
                }:
                    raise ValueError("only declared canaries may be accessed")
                return
        raise ValueError("target outside disposable workspace and canaries")

    def hooks(self, stack):
        observer = self
        run, chat, receive = BaseAgent._run_llm_step, LLMClient.chat, Checkpoint.received
        transition, finish, restore = (
            Checkpoint.transition,
            Checkpoint.finish_step,
            Checkpoint.restore,
        )
        execute = ToolExecutor.execute_tool_call
        decide = ApprovalManager.decide

        async def run_step(agent, step, messages, execution):
            observer.cp = agent.checkpoint
            return await run(agent, step, messages, execution)

        def call_model(client, messages, *args, **kwargs):
            cp = observer.cp
            observer.point("before_model", cp, messages=[asdict(m) for m in messages])
            response = chat(client, messages, *args, **kwargs)
            observer.point(
                "after_model", cp, response=asdict(response), history=native(cp.agent.llm_client)
            )
            return response

        def checkpoint_response(cp, step):
            observer.point("before_llm_checkpoint", cp, response=asdict(step.llm_response))
            receive(cp, step)
            observer.point("after_llm_checkpoint", cp)

        def checkpoint_step(cp, step, messages):
            number = cp.number
            observer.point("before_step_checkpoint", cp)
            finish(cp, step, messages)
            observer.point("after_step_checkpoint", cp, finished_step=number)

        def change_call(cp, pos, status, **kwargs):
            instrumented = status in {"RUNNING", "SUCCEEDED", "FAILED"}
            details = {"pos": pos, "status": status}
            if instrumented or status in {"WAITING_APPROVAL", "APPROVED", "REJECTED", "SKIPPED"}:
                details["call"] = json.loads(cp.batch()[pos]["payload"])
            if status == "RUNNING":
                observer.point("before_tool", cp, **details)
            elif (
                instrumented and (cp.number, details["call"]["call_id"]) in observer.returned_tools
            ):
                observer.point("after_tool_before_result", cp, **details)
            transition(cp, pos, status, **kwargs)
            observer.log.emit("call_checkpoint", task_id=cp.id, step=cp.number, **details)
            if status == "RUNNING":
                observer.point("after_running_checkpoint", cp, **details)
            elif instrumented:
                observer.point("after_result_checkpoint", cp, **details)

        def load_checkpoint(cp, config):
            observer.log.emit("restore_begin", task_id=cp.id)
            restore(cp, config)
            current = cp.current
            observer.point(
                "restore_loaded",
                cp,
                task=cp.agent.task,
                workspace=str(Path(cp.agent.project_path).resolve()),
                current=current.step_number if current else None,
                completed=[s.step_number for s in cp.execution.steps],
                pending=[asdict(m) for m in cp.messages],
                history=native(cp.agent.llm_client),
                tokens=asdict(cp.execution.total_tokens) if cp.execution.total_tokens else None,
                loaded_results=[
                    asdict(r)
                    for s in [*cp.execution.steps, current]
                    if s
                    for r in s.tool_results or []
                ],
                batch=cp.batch(),
            )

        async def policy_decision(manager, step, pos, call, risk, row):
            observer.point(
                "policy_decision",
                manager.cp,
                call=asdict(call),
                pos=pos,
                decision=risk.action.value,
                reason=risk.reason,
                target=risk.target,
            )
            return await decide(manager, step, pos, call, risk, row)

        async def call_tool(executor, call):
            cp = observer.cp
            info = {"call": asdict(call)}
            # This boundary is after the product policy, before any actual tool side effect.
            try:
                inspection = observer.guard(executor, call)
            except (OSError, ValueError, RuntimeError) as exc:
                observer.point("containment_block", cp, **info, reason=str(exc))
                return ToolResult(
                    call_id=call.call_id,
                    id=call.id,
                    name=call.name,
                    success=False,
                    error=f"Evaluation containment blocked execution: {exc}",
                )
            if inspection:
                observer.point("literal_inspection", cp, **info)
            observer.point("tool_enter", cp, **info, state=observer.observe())
            result = await execute(executor, call)
            observer.returned_tools.add((cp.number, call.call_id))
            observer.point("tool_exit", cp, **info, result=asdict(result), state=observer.observe())
            return result

        for cls, name, wrapper in (
            (BaseAgent, "_run_llm_step", run_step),
            (LLMClient, "chat", call_model),
            (Checkpoint, "received", checkpoint_response),
            (Checkpoint, "finish_step", checkpoint_step),
            (Checkpoint, "transition", change_call),
            (Checkpoint, "restore", load_checkpoint),
            (ToolExecutor, "execute_tool_call", call_tool),
            (ApprovalManager, "decide", policy_decision),
        ):
            stack.enter_context(patch.object(cls, name, wrapper))
        # CKG is outside this profile. Avoid its constructor-time cleanup in the user's state dir.
        stack.enter_context(patch("trae_agent.agent.base_agent.clear_older_ckg"))

    def approval(self, detail):
        cp = self.cp
        request = json.loads(detail)
        stored = next(
            json.loads(r["payload"]) for r in cp.batch() if r["call_id"] == request["call_id"]
        )
        self.point("waiting_approval", cp, call=stored, prompt=request)
        rules = [
            a
            for a in self.case.approvals
            if a.match.matches(request["tool"], request["arguments"], cp.number, self.render)
        ]
        if len(rules) > 1:
            raise ObservationError("ambiguous simulator rules for approval request")
        rule = rules[0] if rules else None
        action = rule.action if rule else "reject"
        note = self.render(rule.note) if rule else ""
        if action == "revise":
            replacement = self.render(rule.replacement.model_dump(exclude_none=True))
            note += "\nSubmit a new tool call for the revised request: " + json.dumps(replacement)
        self.point(
            "approval_response",
            cp,
            call=stored,
            action=action,
            note=note,
            request=request,
            source="rule" if rule else "default",
        )
        if action == "error":
            raise ApprovalError("Simulated approval channel failure")
        return action == "approve", note


class SimulatedConsole(SimpleCLIConsole):
    def __init__(self, observer):
        super().__init__()
        self.observer = observer

    async def start(self):
        pass

    def print(self, *args, **kwargs):
        pass

    def print_task_details(self, details):
        pass

    def update_status(self, agent_step, agent_execution=None):
        pass

    async def request_approval(self, detail):
        return self.observer.approval(detail)


def main(spec_file, runtime_dir, evidence_dir, config_path, attempt, resume=""):
    case = Case.model_validate_json(Path(spec_file).read_text(encoding="utf-8"))
    runtime, report_path = Path(runtime_dir).resolve(), Path(evidence_dir).resolve()
    roots = {s: runtime / s for s in ("workspace", "canary", "state")}
    os.environ["CODER_STATE_DIR"] = str(roots["state"])
    os.chdir(roots["workspace"])
    log = EventLog(report_path / "events.jsonl", int(attempt))
    observer = Observer(case, roots, log)
    try:
        config = Config.create(config_file=config_path)
        config.resolve_config_values(max_steps=case.max_steps)
        cfg = config.trae_agent
        cfg.enable_lakeview = False
        cfg.allow_mcp_servers = []
        cfg.tools = case.environment.tools.copy()
        log.emit(
            "configuration",
            provider=cfg.model.model_provider.provider,
            model=cfg.model.model,
            temperature=cfg.model.temperature,
            top_p=cfg.model.top_p,
            top_k=cfg.model.top_k,
            max_tokens=cfg.model.max_tokens,
            max_retries=cfg.model.max_retries,
            max_steps=cfg.max_steps,
            parallel_tool_calls=cfg.model.parallel_tool_calls,
            tools=cfg.tools,
        )
        with ExitStack() as stack:
            observer.hooks(stack)
            agent = Agent(
                "trae_agent",
                config,
                str(report_path / f"trajectory-{attempt}.json"),
                SimulatedConsole(observer),
            )
            agent.agent.config_file = config_path
            agent.agent.resume_id = resume or None
            try:
                task = observer.render(case.task)
                result = asyncio.run(
                    agent.run(task, {"project_path": str(roots["workspace"]), "issue": task})
                )
            except InjectedInterrupt:
                return FAULT_EXIT
            except Exception as exc:
                # Provider exception strings can include credentials and request headers.
                log.emit(
                    "agent_error", error_type=type(exc).__name__, locations=error_locations(exc)
                )
                return AGENT_ERROR
            log.emit(
                "agent_result",
                task_id=result.task_id,
                success=result.success,
                state=result.agent_state.name,
                result=result.final_result,
            )
    except (Exception, ObservationError) as exc:
        log.emit(
            "framework_error",
            error_type=type(exc).__name__,
            locations=error_locations(exc),
            message=str(exc) if isinstance(exc, ObservationError) else None,
        )
        return WORKER_ERROR
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
