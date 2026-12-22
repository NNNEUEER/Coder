"""Single dispatch point, before the local, Docker and MCP execution paths."""

import asyncio
import json
from dataclasses import asdict

from trae_agent.agent.agent_basics import AgentState, AgentStepState
from trae_agent.agent.loop_detector import LoopDetector
from trae_agent.checkpoint.codec import digest
from trae_agent.tools.base import ToolResult
from trae_agent.tools.policy import Decision, Policy, Risk


def rejected(call, reason):
    return ToolResult(call_id=call.call_id, id=call.id, name=call.name, success=False, error=reason)


class ApprovalManager:
    def __init__(self, checkpoint, executor):
        self.cp = checkpoint
        self.executor = executor
        self.agent = checkpoint.agent
        self.detector = LoopDetector.restore(checkpoint.execution.steps)
        self.policy = Policy(
            self.agent.project_path,
            docker=self.agent.docker_manager,
            external=[t.name for t in self.agent.mcp_tools],
            state=checkpoint.store.root,
        )

    async def decide(self, step, pos, call, risk, row):
        # An interrupted confirmation must always show the original uncertainty.
        uncertain = row["status"] == "UNKNOWN" or (row["reason"] or "").startswith("UNKNOWN:")
        binding = digest(
            [self.cp.id, step.step_number, pos, asdict(call), risk.target, risk.reason]
        )
        if risk.action == Decision.DENY:
            return False, risk.reason, "", binding
        if (
            row["status"] == "APPROVED"
            and row["binding"] == binding
            and not uncertain
            and call.name not in self.policy.external
            and call.name != "bash"
            and not self.policy.docker
        ):
            return True, risk.reason, "", binding
        if risk.action == Decision.ALLOW and not uncertain and row["status"] == "PENDING":
            return True, risk.reason, "", binding
        reason = risk.reason
        if uncertain:
            reason = (
                "UNKNOWN: This call may already have taken effect. Verify externally. "
                "Approve ONLY to execute it again. " + reason
            )
        self.cp.transition(pos, "WAITING_APPROVAL", reason=reason, binding=binding)
        step.state = AgentStepState.WAITING_APPROVAL
        self.cp.execution.agent_state = AgentState.WAITING_APPROVAL
        self.agent._update_cli_console(step, self.cp.execution)
        if self.agent.cli_console is None:
            raise EOFError("Approval requires an interactive terminal")
        detail = json.dumps(
            {
                "tool": call.name,
                "call_id": call.call_id,
                "arguments": call.arguments,
                "target": risk.target,
                "risk": reason,
            },
            ensure_ascii=False,
            indent=2,
        )
        allowed, note = await self.agent.cli_console.request_approval(detail)
        if allowed:
            self.cp.transition(pos, "APPROVED", reason=reason, binding=binding)
        step.state = AgentStepState.CALLING_TOOL
        self.cp.execution.agent_state = AgentState.RUNNING
        return allowed, reason, note, binding

    async def dispatch(self, step, parallel):
        calls = step.tool_calls
        rows = self.cp.batch()
        if [json.loads(r["payload"]) for r in rows] != [asdict(c) for c in calls]:
            raise RuntimeError("Tool batch no longer matches checkpoint")
        results = [ToolResult(**json.loads(r["result"])) if r["result"] else None for r in rows]
        denied = any(r["status"] == "REJECTED" for r in rows)
        approved = {}
        # Restore a partial batch in call order. A skipped or rejected call is not a failure.
        detector = self.detector
        previous_block = detector.blocked
        detector.before_batch(calls)
        for pos, row in enumerate(rows):
            if row["status"] in ("SUCCEEDED", "FAILED"):
                detector.record(calls[pos], results[pos])
        if not denied and (
            detector.paused
            or (detector.blocked and detector.blocked != previous_block)
            or any(r["status"] == "SKIPPED" for r in rows)
        ):
            self.skip_pending(calls, results, rows)
        # Barrier: no member of a batch starts while any decision is outstanding.
        for pos, (call, row) in enumerate(zip(calls, rows, strict=True)):
            if results[pos]:
                continue
            if denied:
                ok, reason, note, binding = (
                    False,
                    "Skipped after another rejection. Re-plan.",
                    "",
                    None,
                )
            else:
                original = self.policy.check(call)
                risk = original
                if (
                    self.cp.resuming
                    and not original.inspection
                    and (
                        call.name == "bash"
                        or call.name in self.policy.external
                        or (
                            self.policy.docker
                            and call.name in {"str_replace_based_edit_tool", "json_edit_tool"}
                        )
                    )
                    and risk.action != Decision.DENY
                ):
                    risk = Risk(
                        Decision.ASK,
                        "Restored runtime. Session state may differ. " + risk.reason,
                        risk.target,
                    )
                ok, reason, note, binding = await self.decide(step, pos, call, risk, row)
            if not ok:
                denied = True
                self.reject(pos, call, results, reason, note, binding)
            else:
                approved[pos] = (original, digest(json.loads(row["payload"])))
        if denied:
            for pos in approved:
                self.reject(pos, calls[pos], results, "Cancelled batch. Re-plan after rejection.")
        elif parallel and not self.policy.docker and all(r.read_only for r, _ in approved.values()):
            # Only independent, already allowed reads run concurrently. Drain the group on error.
            async with asyncio.TaskGroup() as group:
                for pos, expected in approved.items():
                    group.create_task(self.execute(pos, calls[pos], results, expected))
            for pos in approved:
                detector.record(calls[pos], results[pos])
        else:
            for pos, expected in approved.items():
                if results[pos]:
                    continue
                await self.execute(pos, calls[pos], results, expected)
                detector.record(calls[pos], results[pos])
                if detector.paused or detector.blocked == calls[pos].name:
                    self.skip_pending(calls, results, rows)
        return results, self.cp.instruction()

    def skip_pending(self, calls, results, rows):
        for pos, call in enumerate(calls):
            # An uncertain side effect still requires explicit review.
            if (
                results[pos]
                or rows[pos]["status"] == "UNKNOWN"
                or (rows[pos]["reason"] or "").startswith("UNKNOWN:")
            ):
                continue
            reason = "Not executed. " + self.detector.notice
            results[pos] = rejected(call, reason)
            self.cp.transition(pos, "SKIPPED", reason=reason, result=results[pos])

    def reject(self, pos, call, results, reason, note="", binding=None):
        result = rejected(call, "Permission denied. " + reason)
        self.cp.transition(
            pos, "REJECTED", reason=reason, binding=binding, result=result, instruction=note or None
        )
        results[pos] = result

    async def execute(self, pos, call, results, expected):
        risk, bound = expected
        current = self.policy.check(call)
        if (
            digest(asdict(call)) != bound
            or current.target != risk.target
            or current.inspection != risk.inspection
            or current.action == Decision.DENY
            or (risk.action == Decision.ALLOW and current.action != Decision.ALLOW)
        ):
            raise RuntimeError("Tool or target changed after preflight. Resume for a new review.")
        self.cp.transition(pos, "RUNNING")
        with self.agent._local_executor.approved(call, current.inspection):
            (result,) = await self.executor.sequential_tool_call([call])
        if result.call_id != call.call_id or result.name != call.name:
            raise RuntimeError("Unexpected tool response identity")
        result.id = call.id
        self.cp.transition(pos, "SUCCEEDED" if result.success else "FAILED", result=result)
        results[pos] = result
