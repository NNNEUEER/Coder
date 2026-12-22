"""Durability boundaries for one AgentExecution, owned by one process."""

import json
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from trae_agent.agent.agent_basics import AgentExecution, AgentState, AgentStep, AgentStepState
from trae_agent.checkpoint import codec
from trae_agent.checkpoint.store import TTL, Store, encode
from trae_agent.tools.base import ToolResult
from trae_agent.utils.llm_clients.llm_basics import LLMUsage


class Checkpoint:
    def __init__(self, store, task_id, agent):
        self.store = store
        self.id = task_id
        self.agent = agent
        self.started = time.monotonic()
        self.offset = 0
        self.number = 1
        self.current = None
        self.execution = AgentExecution(agent.task, [])
        self.messages = agent.initial_messages
        self.resuming = False
        self.container = None

    @classmethod
    @contextmanager
    def open(cls, agent):
        store = Store()
        task_id = agent.resume_id or store.new_id()
        with store.lock(task_id):
            self = cls(store, task_id, agent)
            config = codec.settings(agent, agent.config_file, agent.console_type)
            if agent.resume_id:
                self.restore(config)
            else:
                self.create(config)
            try:
                yield self
            except BaseException as exc:
                self.interrupt(exc)
                raise

    @property
    def elapsed(self):
        return self.offset + time.monotonic() - self.started

    @contextmanager
    def write(self, **changes):
        now = time.time()
        changes.update(updated_at=now, expires_at=now + TTL, elapsed=self.elapsed)
        with self.store.transaction() as db:
            yield db
            update = ", ".join(f"{key}=?" for key in changes)
            if (
                db.execute(
                    f"UPDATE tasks SET {update} WHERE task_id=?", (*changes.values(), self.id)
                ).rowcount
                != 1
            ):
                raise RuntimeError("Checkpoint task disappeared")
        self.store.sync()

    def create(self, config):
        now = time.time()
        with self.write() as db:
            db.execute(
                """INSERT INTO tasks(task_id,task,workspace,config,created_at,updated_at,
                expires_at,status,phase,pending,history) VALUES(?,?,?,?,?,?,?,'RUNNING','LLM',?,?)""",
                (
                    self.id,
                    self.agent.task,
                    str(Path(self.agent.project_path).resolve()),
                    encode(config),
                    now,
                    now,
                    now + TTL,
                    encode([asdict(m) for m in self.messages]),
                    encode(codec.native(self.agent.llm_client)),
                ),
            )
            self._inputs(db, self.messages)

    def _inputs(self, db, messages):
        # Ordinal zero identifies the single assistant response in this step.
        db.executemany(
            "INSERT INTO messages VALUES(?,?,?,?,?)",
            [
                (self.id, self.number, i - len(messages), m.role, encode(asdict(m)))
                for i, m in enumerate(messages)
            ],
        )

    def restore(self, config):
        row = self.store.get(self.id)
        original = json.loads(row["config"])
        if (
            row["expires_at"] <= time.time()
            or row["task"] != self.agent.task
            or row["workspace"] != str(Path(self.agent.project_path).resolve())
        ):
            raise ValueError("Expired task, changed workspace or task mismatch")
        for key in original.keys() - {"console_type", "config_file", "max_steps"}:
            if original[key] != config.get(key):
                raise ValueError(f"Cannot resume with changed {key}")
        self.resuming = True
        self.offset = row["elapsed"]
        self.container = row["container"]
        self.number = row["step"]
        self.messages = codec.pending(row["pending"])
        self.execution.agent_state = AgentState.RESTORING
        if row["tokens"]:
            self.execution.total_tokens = LLMUsage(**json.loads(row["tokens"]))
        if self.number > config["max_steps"]:
            raise ValueError("Step limit exhausted. Resume with a higher --max-steps.")
        codec.restore_native(self.agent.llm_client, json.loads(row["history"]))
        with self.write(status="RUNNING", error=None, config=encode(config)) as db:
            db.execute(
                "UPDATE calls SET status='UNKNOWN' WHERE task_id=? AND status='RUNNING'", (self.id,)
            )
            inputs = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT body FROM messages WHERE task_id=? AND step=? AND ordinal<0 ORDER BY ordinal",
                    (self.id, self.number),
                )
            ]
            if not inputs or inputs != json.loads(row["pending"]):
                raise ValueError("Missing or inconsistent pending messages")
            for item in db.execute("SELECT * FROM steps WHERE task_id=? ORDER BY step", (self.id,)):
                resp = codec.response(item["response"])
                step = AgentStep(
                    item["step"],
                    AgentStepState(item["state"]),
                    llm_response=resp,
                    llm_usage=resp.usage,
                    tool_calls=resp.tool_calls,
                    reflection=item["reflection"],
                )
                rows = self.calls(db, step.step_number)
                if [json.loads(c["payload"]) for c in rows] != [
                    asdict(c) for c in resp.tool_calls or []
                ]:
                    raise ValueError("Tool calls do not match assistant response")
                if step.step_number != len(self.execution.steps) + 1:
                    raise ValueError("Missing step in checkpoint")
                step.tool_results = []
                for pos, entry in enumerate(rows):
                    terminal = entry["status"] in {"SUCCEEDED", "REJECTED", "FAILED", "SKIPPED"}
                    if (
                        not terminal
                        and entry["status"]
                        not in {"PENDING", "UNKNOWN", "APPROVED", "WAITING_APPROVAL"}
                        or terminal != bool(entry["result"])
                        or pos != entry["pos"]
                        or entry["call_id"] != resp.tool_calls[pos].call_id
                    ):
                        raise ValueError("Inconsistent tool status or missing result")
                    if terminal:
                        result = ToolResult(**json.loads(entry["result"]))
                        if (
                            result.call_id != entry["call_id"]
                            or result.name != resp.tool_calls[pos].name
                            or result.success != (entry["status"] == "SUCCEEDED")
                        ):
                            raise ValueError("Tool result does not match original call")
                        step.tool_results.append(result)
                if step.step_number == self.number:
                    step.state = AgentStepState.RESTORING
                    self.current = step
                else:
                    if step.state != AgentStepState.COMPLETED or len(step.tool_results) != len(
                        rows
                    ):
                        raise ValueError("Incomplete previous step")
                    step.extra = {"call_statuses": [r["status"] for r in rows]}
                    self.execution.steps.append(step)
            if len(self.execution.steps) != self.number - 1 or row["phase"] != (
                "TOOLS" if self.current else "LLM"
            ):
                raise ValueError("Inconsistent checkpoint phase")

    def ready(self):
        names = [tool.name for tool in self.agent.tools]
        if len({name.lower().replace("_", "") for name in names}) != len(names):
            raise ValueError("Duplicate tool name or MCP collision")
        manifest = codec.digest([tool.json_definition() for tool in self.agent.tools])
        prev = self.store.get(self.id)["manifest"]
        if prev and prev != manifest:
            raise ValueError(
                "Tools or schemas changed. Restore the previous MCP and tool configuration."
            )
        with self.write(
            manifest=manifest, container=getattr(self.agent.docker_manager, "container_id", None)
        ):
            pass

    def calls(self, db, step):
        return db.execute(
            "SELECT * FROM calls WHERE task_id=? AND step=? ORDER BY pos", (self.id, step)
        ).fetchall()

    def batch(self):
        with self.store.transaction() as db:
            return [dict(r) for r in self.calls(db, self.number)]

    def received(self, step):
        resp = step.llm_response
        raw = encode(asdict(resp))
        with self.write(
            phase="TOOLS",
            history=encode(codec.native(self.agent.llm_client)),
            tokens=encode(asdict(self.execution.total_tokens))
            if self.execution.total_tokens
            else None,
        ) as db:
            db.execute(
                "INSERT INTO steps(task_id,step,response,state) VALUES(?,?,?,?)",
                (self.id, self.number, raw, AgentStepState.CALLING_TOOL.value),
            )
            db.execute(
                "INSERT INTO messages VALUES(?,?,0,'assistant',?)", (self.id, self.number, raw)
            )
            for pos, call in enumerate(resp.tool_calls or []):
                db.execute(
                    """INSERT INTO calls(task_id,step,pos,call_id,payload,status)
                           VALUES(?,?,?,?,?,'PENDING')""",
                    (self.id, self.number, pos, call.call_id, encode(asdict(call))),
                )

    def transition(self, pos, status, *, reason=None, binding=None, result=None, instruction=None):
        waiting = status == "WAITING_APPROVAL"
        state = AgentStepState.WAITING_APPROVAL if waiting else AgentStepState.CALLING_TOOL
        with self.write(status="WAITING_APPROVAL" if waiting else "RUNNING") as db:
            db.execute(
                "UPDATE steps SET state=? WHERE task_id=? AND step=?",
                (state.value, self.id, self.number),
            )
            key = (self.id, self.number, pos)
            changed = db.execute(
                """UPDATE calls SET status=?,reason=coalesce(?,reason),
                binding=coalesce(?,binding),result=? WHERE task_id=? AND step=? AND pos=? AND result IS NULL""",
                (status, reason, binding, encode(asdict(result)) if result else None, *key),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Missing or terminal tool call")
            if status in {"WAITING_APPROVAL", "REJECTED", "APPROVED"}:
                db.execute(
                    """INSERT INTO approvals(task_id,step,pos,at,decision,reason,instruction,binding)
                              VALUES(?,?,?,?,?,?,?,?)""",
                    (*key, time.time(), status, reason, instruction, binding),
                )
            if result:
                db.execute(
                    "INSERT INTO messages VALUES(?,?,?,'tool',?)",
                    (self.id, self.number, pos + 1, encode(asdict(result))),
                )

    def instruction(self):
        with self.store.transaction() as db:
            row = db.execute(
                """SELECT instruction FROM approvals WHERE task_id=? AND step=?
                         AND instruction IS NOT NULL ORDER BY id DESC LIMIT 1""",
                (self.id, self.number),
            ).fetchone()
            return row[0] if row else None

    def finish_step(self, step, messages):
        self.messages = messages
        done = self.execution.success
        with self.write(
            step=self.number if done else self.number + 1,
            phase="DONE" if done else "LLM",
            status=self.execution.agent_state.name,
            final_result=self.execution.final_result,
            pending=encode([asdict(m) for m in messages]),
        ) as db:
            if any(not c["result"] for c in self.calls(db, self.number)):
                raise RuntimeError("Missing tool result")
            db.execute(
                "UPDATE steps SET state=?,reflection=? WHERE task_id=? AND step=?",
                (step.state.value, step.reflection, self.id, self.number),
            )
            if not done:
                self.number += 1
                self._inputs(db, messages)

    def interrupt(self, exc):
        # Never serialize exception objects, request headers or provider clients.
        with self.store.transaction() as db:
            row = db.execute("SELECT status FROM tasks WHERE task_id=?", (self.id,)).fetchone()
            if not row or row[0] == "COMPLETED":
                return
            waiting = db.execute(
                "SELECT 1 FROM calls WHERE task_id=? AND status='WAITING_APPROVAL'", (self.id,)
            ).fetchone()
            paused = isinstance(exc, (KeyboardInterrupt, EOFError)) or (
                isinstance(exc, BaseException) and not isinstance(exc, Exception)
            )
            status = "WAITING_APPROVAL" if waiting else "PAUSED" if paused else "ERROR"
            now = time.time()
            error = type(exc).__name__ if not isinstance(exc, str) else exc
            if isinstance(exc, (OSError, ValueError, RuntimeError)):
                error += ": " + str(exc)[:1000]
                provider = self.agent.model_config.model_provider
                for secret in (provider.api_key, provider.base_url):
                    if secret:
                        error = error.replace(secret, "[redacted]")
            db.execute(
                "UPDATE calls SET status='UNKNOWN' WHERE task_id=? AND status='RUNNING'", (self.id,)
            )
            db.execute(
                """UPDATE tasks SET status=?,error=?,updated_at=?,expires_at=?,elapsed=?
                         WHERE task_id=?""",
                (status, error, now, now + TTL, self.elapsed, self.id),
            )
            db.execute(
                "UPDATE steps SET state=?, error=? WHERE task_id=? AND step=?",
                (status.lower(), error, self.id, self.number),
            )
        self.store.sync()
