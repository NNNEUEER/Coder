"""Fault injection at the actual Agent Loop and native OpenAI client boundaries."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner

from trae_agent.agent import Agent
from trae_agent.agent.agent_basics import AgentState
from trae_agent.checkpoint.session import Checkpoint
from trae_agent.checkpoint.store import Busy, Store
from trae_agent.cli import cli
from trae_agent.tools.approval import ApprovalManager
from trae_agent.tools.base import ToolCall, ToolExecResult
from trae_agent.tools.policy import EDITOR, Decision, Policy
from trae_agent.utils.cli.rich_console import RichCLIConsole
from trae_agent.utils.cli.simple_console import SimpleCLIConsole
from trae_agent.utils.config import Config
from trae_agent.utils.llm_clients.openai_client import OpenAIClient

CONFIG = """
agents:
  trae_agent:
    model: coder
    enable_lakeview: false
    max_steps: 5
    tools: [bash, str_replace_based_edit_tool, task_done]
model_providers:
  openai:
    provider: openai
    api_key: never-store-this-key
models:
  coder:
    model: test-model
    model_provider: openai
    max_tokens: 1024
    temperature: 0.2
    top_p: 1
    top_k: 0
    max_retries: 0
    parallel_tool_calls: true
"""


def reply(*calls):
    return Obj(
        output=[
            Obj(
                type="function_call",
                id="fc_" + c.call_id,
                call_id=c.call_id,
                arguments=json.dumps(c.arguments),
                name=c.name,
                status="completed",
            )
            for c in calls
        ],
        model="test-model",
        status="completed",
        usage=Obj(
            input_tokens=12,
            output_tokens=3,
            input_tokens_details=Obj(cached_tokens=1),
            output_tokens_details=Obj(reasoning_tokens=2),
        ),
    )


DONE = reply(ToolCall("task_done", "end"))


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.cfg = self.home / "config.yaml"
        self.cfg.write_text(CONFIG)
        self.enterContext(
            patch.dict(
                os.environ,
                CODER_STATE_DIR=str(self.home / "state"),
                OPENAI_API_KEY="",
                OPENAI_BASE_URL="",
                TRAE_CONFIG_FILE=str(self.cfg),
            )
        )
        self.enterContext(patch("trae_agent.agent.base_agent.clear_older_ckg"))
        self.enterContext(patch("openai.OpenAI"))
        self.api = self.enterContext(patch.object(OpenAIClient, "_create_openai_response"))
        self.store = Store()
        self.task = "add comment\npreserve exact text"
        self.args = {"project_path": str(self.root), "issue": self.task}
        self.files = [self.root / "a.txt", self.root / "b.txt"]
        self.edits = [
            ToolCall(EDITOR, str(i), {"command": "create", "path": str(p), "file_text": "changed"})
            for i, p in enumerate(self.files)
        ]
        self.risky = ToolCall(
            EDITOR,
            "risk",
            {"command": "create", "path": str(self.home / "outside"), "file_text": "value"},
        )

    def agent(self, resume=None, console=None, docker=None):
        config = Config.create(config_string=CONFIG)
        a = Agent("trae_agent", config, str(self.home / "trace.json"), console, docker)
        a.agent.config_file = str(self.cfg)
        a.agent.resume_id = resume
        return a

    def execute(self, a):
        return asyncio.run(a.run(self.task, self.args))

    def query(self, sql):
        with closing(self.store.connect()) as db:
            return [dict(r) for r in db.execute(sql)]

    def only(self):
        (row,) = self.store.sync(startup=True)
        return row["task_id"]

    def test_normal_and_private(self):
        self.api.side_effect = [reply(*self.edits), DONE]
        result = self.execute(self.agent())
        self.assertTrue(result.success)
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(result.total_tokens.input_tokens, 24)
        self.assertEqual(self.store.sync(), [])
        self.assertEqual(self.query("SELECT status FROM tasks"), [{"status": "COMPLETED"}])
        self.assertEqual(len(self.query("SELECT * FROM calls WHERE status='SUCCEEDED'")), 3)
        self.assertNotIn(b"never-store-this-key", self.store.path.read_bytes())
        self.assertTrue(json.loads((self.home / "trace.json").read_text("utf8"))["success"])

    def test_after_response_before_dispatch(self):
        self.api.side_effect = [reply(*self.edits), DONE]
        with (
            patch.object(ApprovalManager, "dispatch", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.execute(self.agent())
        key = self.only()
        self.assertFalse(self.files[0].exists())
        self.assertNotIn("never-store-this-key", self.store.index.read_text())
        result = self.execute(self.agent(key))
        self.assertTrue(result.success)
        self.assertEqual(self.api.call_count, 2)
        items = self.api.call_args.args[0]
        self.assertEqual(
            [m.get("call_id") for m in items if m.get("call_id")], ["0", "1", "0", "1", "end"]
        )
        self.assertEqual(result.total_tokens.reasoning_tokens, 4)

    def test_partial_batch_and_durable_results(self):
        self.api.side_effect = [reply(*self.edits), DONE]
        old = Checkpoint.transition

        def crash(cp, pos, status, **kwargs):
            old(cp, pos, status, **kwargs)
            if status == "SUCCEEDED":
                raise KeyboardInterrupt

        with patch.object(Checkpoint, "transition", crash), self.assertRaises(KeyboardInterrupt):
            self.execute(self.agent())
        self.assertTrue(self.files[0].exists())
        self.assertFalse(self.files[1].exists())
        self.files[0].unlink()
        result = self.execute(self.agent(self.only()))
        self.assertFalse(self.files[0].exists())
        self.assertTrue(self.files[1].exists())
        self.assertTrue(result.steps[0].tool_results[0].success)
        self.assertEqual(self.api.call_count, 2)

    def test_unknown_effect_never_auto_retries(self):
        self.api.side_effect = [reply(*self.edits), DONE]
        old = Checkpoint.transition

        def crash(cp, pos, status, **kwargs):
            if status == "SUCCEEDED":
                raise sqlite3.OperationalError("disk full")
            old(cp, pos, status, **kwargs)

        with (
            patch.object(Checkpoint, "transition", crash),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.execute(self.agent())
        self.assertTrue(self.files[0].exists())
        key = self.only()
        self.assertEqual(self.query("SELECT status FROM calls WHERE pos=0")[0]["status"], "UNKNOWN")
        self.files[0].unlink()
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(False, "verify instead"))
        result = self.execute(self.agent(key, ui))
        self.assertIn("UNKNOWN", ui.request_approval.call_args.args[0])
        self.assertTrue(result.success)
        self.assertFalse(any(p.exists() for p in self.files))
        self.assertEqual([r.call_id for r in result.steps[0].tool_results], ["0", "1"])

    def test_waiting_exit_and_reject_barrier(self):
        self.api.side_effect = [reply(self.edits[0], self.risky, self.edits[1]), DONE]
        with self.assertRaises(EOFError):
            self.execute(self.agent())
        key = self.only()
        self.assertEqual(self.store.get(key)["status"], "WAITING_APPROVAL")
        self.assertFalse(self.files[0].exists())
        with patch("builtins.input", side_effect=["", "do not write"]):
            result = self.execute(self.agent(key, SimpleCLIConsole()))
        self.assertTrue(result.success)
        self.assertFalse(any(p.exists() for p in self.files))
        self.assertFalse((self.home / "outside").exists())
        self.assertEqual([r.call_id for r in result.steps[0].tool_results], ["0", "risk", "1"])
        self.assertEqual(self.api.call_args.args[0][-2]["content"], "do not write")
        self.assertEqual(self.api.call_count, 2)

    def test_approved_before_dispatch(self):
        self.api.side_effect = [reply(self.risky), DONE]
        old = Checkpoint.transition

        def crash(cp, pos, status, **kwargs):
            old(cp, pos, status, **kwargs)
            if status == "APPROVED":
                raise KeyboardInterrupt

        with (
            patch("builtins.input", return_value="y"),
            patch.object(Checkpoint, "transition", crash),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.execute(self.agent(console=SimpleCLIConsole()))
        self.assertFalse((self.home / "outside").exists())
        self.assertTrue(self.execute(self.agent(self.only())).success)
        self.assertEqual((self.home / "outside").read_text(), "value")

    def test_index_repair_expiry_and_lock(self):
        self.api.return_value = reply(self.risky)
        with self.assertRaises(EOFError):
            self.execute(self.agent())
        key = self.only()
        for text in ["invalid", "[]", '[{"task_id":"ghost"}]']:
            self.store.index.write_text(text)
            self.assertEqual(self.only(), key)
        with self.store.lock(key):
            with self.assertRaises(Busy):
                self.execute(self.agent(key))
            with self.store.transaction() as db:
                db.execute("UPDATE tasks SET expires_at=0")
            self.assertEqual(self.only(), key)
            script = "from trae_agent.checkpoint.store import Store; import sys;sys.exit(0 if Store().active(sys.argv[1]) else 1)"
            subprocess.run([sys.executable, "-B", "-c", script, key], check=True, timeout=60)
        self.assertEqual(self.store.sync(startup=True), [])
        for table in ["messages", "steps", "calls", "approvals", "tasks"]:
            self.assertFalse(self.query(f"SELECT * FROM {table}"))

    def test_failed_request_recovers_native_history(self):
        self.api.side_effect = [reply(self.edits[0]), RuntimeError("no network"), DONE]
        with self.assertRaises(RuntimeError):
            self.execute(self.agent())
        key = self.only()
        self.files[0].unlink()
        result = self.execute(self.agent(key))
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(result.total_tokens.input_tokens, 24)
        self.assertFalse(self.files[0].exists())
        self.assertEqual(
            len([m for m in self.api.call_args.args[0] if m.get("type") == "function_call_output"]),
            1,
        )

    def test_cli_resume_offer_abandon(self):
        runner = CliRunner()
        self.api.side_effect = [reply(self.risky), DONE, reply(self.risky), DONE]
        args = [
            "run",
            "old",
            "--working-dir",
            str(self.root),
            "--trajectory-file",
            str(self.home / "trace.json"),
        ]
        with runner.isolated_filesystem(temp_dir=self.home):
            self.assertNotEqual(runner.invoke(cli, args, input="").exit_code, 0)
            key = self.only()
            self.assertIn(key, runner.invoke(cli, ["tasks"]).output)
            res = runner.invoke(cli, ["run", "ignore this"], input="y\nn\ntry something else\n")
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertEqual(len(self.query("SELECT * FROM tasks")), 1)
            self.assertNotEqual(runner.invoke(cli, args, input="").exit_code, 0)
            key = self.only()
            res = runner.invoke(cli, ["abandon", key, "--yes"])
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertFalse(self.store.sync())

    def test_policy(self):
        policy = Policy(self.root)
        for name in [".env", ".git/config", "passwords.txt", "../other", ".ssh/id_ed25519"]:
            self.assertNotEqual(policy.file(name).action, Decision.ALLOW)
        for command in [
            "cat file && echo other",
            "chmod 777 file",
            "cat .env",
            "ls > file",
            "git reset --hard",
        ]:
            self.assertEqual(policy.command(command, False).action, Decision.ASK)
        self.assertEqual(policy.command("rm -rf /", False).action, Decision.DENY)
        self.assertEqual(policy.file(str(self.store.path)).action, Decision.DENY)
        self.assertEqual(policy.check(self.edits[0]).action, Decision.ALLOW)
        policy.docker = Obj(workspace_dir=self.root, _is_managed=True)
        self.assertEqual(policy.file("/workspace/app.py", True).action, Decision.ALLOW)
        self.assertNotEqual(policy.file("/workspace/../outside", True).action, Decision.ALLOW)

    def test_rich_screen(self):
        async def test():
            from trae_agent.utils.cli.rich_console import RichConsoleApp

            ui = RichCLIConsole()
            ui.app = RichConsoleApp(ui)
            ui._is_running = True
            async with ui.app.run_test() as pilot:
                response = asyncio.create_task(ui.request_approval("Risk [red]"))
                await pilot.pause()
                await pilot.press("n", "enter", "a", "b", "enter")
                self.assertEqual(await asyncio.wait_for(response, 3), (False, "ab"))
                response = asyncio.create_task(ui.request_approval("Risk"))
                await pilot.pause()
                await pilot.press("y", "enter")
                self.assertEqual(await asyncio.wait_for(response, 3), (True, ""))

        asyncio.run(test())

    def test_docker_routes_through_approval_and_reattaches(self):
        from trae_agent.agent.docker_manager import DockerManager

        self.api.side_effect = [reply(ToolCall("bash", "cmd", {"command": "pytest"})), DONE]
        docker = {"workspace_dir": str(self.root), "image": "python:test"}

        def start(manager):
            manager.container_id = "saved-container"

        with (
            patch("docker.from_env"),
            patch.object(DockerManager, "start", start),
            patch.object(DockerManager, "execute", return_value=(0, "passed")) as command,
            patch.object(DockerManager, "reattach") as attach,
        ):
            with self.assertRaises(EOFError):
                self.execute(self.agent(docker=docker))
            command.assert_not_called()
            ui = SimpleCLIConsole()
            ui.request_approval = AsyncMock(return_value=(True, ""))
            self.assertTrue(self.execute(self.agent(self.only(), ui, docker)).success)
            attach.assert_called_once_with("saved-container")
            command.assert_called_once_with("pytest")
            ui.request_approval.assert_awaited_once()

    def test_mcp_stdio_approval_cleanup(self):
        from trae_agent.utils.config import MCPServerConfig

        marker = self.home / "tool-output"
        script = self.home / "service.py"
        script.write_text(
            "from pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n"
            "server=FastMCP('test')\n@server.tool()\ndef demo(text:str)->str:\n"
            "    '''Echo to a local test file.'''\n"
            f"    Path({str(marker)!r}).write_text(text)\n    return text\nserver.run()\n"
        )

        def setup(ui=None, key=None):
            a = self.agent(key, ui)
            servers = {"test": MCPServerConfig(command=sys.executable, args=["-B", str(script)])}
            a.agent.allow_mcp_servers = a.agent_config.allow_mcp_servers = ["test"]
            a.agent.mcp_servers_config = a.agent_config.mcp_servers_config = servers
            return a

        self.api.side_effect = [reply(ToolCall("demo", "external", {"text": "ok"})), DONE]
        first = setup()
        with self.assertRaises(EOFError):
            self.execute(first)
        self.assertFalse(marker.exists())
        self.assertFalse(first.agent.mcp_clients)
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        second = setup(ui, self.only())
        self.assertTrue(self.execute(second).success)
        self.assertEqual(marker.read_text(), "ok")
        self.assertFalse(second.agent.mcp_clients)
        self.assertFalse(second.agent.mcp_tools)
        self.assertFalse(any(t.name == "demo" for t in second.agent.tools))

    def test_symlink_and_batch_denial(self):
        link = self.root / "link"
        outer = self.home / "outside"
        outer.write_text("private")
        try:
            link.symlink_to(outer)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi

            target = self.home / "other-folder"
            target.mkdir()
            _winapi.CreateJunction(str(target), str(link))
            self.addCleanup(link.rmdir)
            link = link / "file"
        self.assertEqual(Policy(self.root).file(str(link)).action, Decision.ASK)

    def test_forbidden_and_error_no_approval_override(self):
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        self.api.side_effect = [
            reply(ToolCall("bash", "danger", {"command": "rm -rf /"}), *self.edits),
            DONE,
        ]
        with patch("trae_agent.tools.bash_tool.BashTool.execute", new_callable=AsyncMock) as run:
            result = self.execute(self.agent(console=ui))
            run.assert_not_awaited()
        ui.request_approval.assert_not_awaited()
        self.assertEqual(len(result.steps[0].tool_results), 3)
        self.assertTrue(all(not r.success for r in result.steps[0].tool_results))
        self.assertFalse(any(p.exists() for p in self.files))

    def test_cli_explicit_resume_step_limit_and_decline(self):
        runner = CliRunner()
        self.api.side_effect = [reply(self.edits[0]), DONE, reply(self.risky), DONE]
        with runner.isolated_filesystem(temp_dir=self.home):
            args = ["run", "old", "--working-dir", str(self.root)]
            r = runner.invoke(cli, args + ["--max-steps", "1"])
            self.assertEqual(r.exit_code, 0, r.output)
            key = self.only()
            res = runner.invoke(cli, ["resume", key, "--max-steps", "5"])
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertEqual(self.store.sync(), [])
            self.assertNotEqual(runner.invoke(cli, args, input="").exit_code, 0)
            r = runner.invoke(cli, ["run", "new"], input="n\n")
            self.assertEqual(r.exit_code, 0, r.output)
            self.assertEqual(self.store.sync(), [])
            self.assertEqual(
                [r["task"] for r in self.query("SELECT task FROM tasks ORDER BY created_at")],
                ["old", "new"],
            )

    def test_rejection_stays_terminal_across_interrupt(self):
        self.api.side_effect = [reply(self.risky, *self.edits), DONE]
        old = Checkpoint.transition

        def crash(cp, pos, status, **kwargs):
            old(cp, pos, status, **kwargs)
            if status == "REJECTED":
                raise KeyboardInterrupt

        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(False, "do not create anything"))
        with patch.object(Checkpoint, "transition", crash), self.assertRaises(KeyboardInterrupt):
            self.execute(self.agent(console=ui))
        result = self.execute(self.agent(self.only()))
        self.assertTrue(result.success)
        self.assertFalse(any(p.exists() for p in self.files))
        self.assertEqual(self.api.call_args.args[0][-2]["content"], "do not create anything")

    def test_actual_parallel_reads(self):
        from trae_agent.tools.edit_tool import TextEditorTool

        old = TextEditorTool.execute
        seen = []

        async def read(tool, args):
            seen.append(args["path"])
            await asyncio.sleep(0)
            if len(seen) != 2:
                raise RuntimeError("not concurrent")
            return await old(tool, args)

        for p in self.files:
            p.write_text("ok")
        self.api.side_effect = [
            reply(
                *[
                    ToolCall(EDITOR, str(i), {"command": "view", "path": str(p)})
                    for i, p in enumerate(self.files)
                ]
            ),
            DONE,
        ]
        with patch.object(TextEditorTool, "execute", read):
            result = self.execute(self.agent())
        self.assertTrue(all(r.success for r in result.steps[0].tool_results))

    def test_hard_exit_committed_running_call(self):
        script = """
import sys,os,asyncio
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path('tests').resolve()))
from test_recovery import Agent,Config,CONFIG,reply,ToolCall,EDITOR,OpenAIClient,Checkpoint
root=Path(sys.argv[1])
orig=Checkpoint.transition
def stop(cp,pos,status,**kwargs):
    if status=='SUCCEEDED':
        os._exit(47)
    orig(cp,pos,status,**kwargs)
with patch('openai.OpenAI'),patch('trae_agent.agent.base_agent.clear_older_ckg'),patch.object(Checkpoint,'transition',stop),patch.object(OpenAIClient,'_create_openai_response',return_value=reply(ToolCall(EDITOR,'one',{'command':'create','path':str(root/'a.txt'),'file_text':'once'}))):
    a=Agent('trae_agent',Config.create(config_string=CONFIG),str(root/'trace.json'))
    asyncio.run(a.run(sys.argv[2],{'project_path':str(root),'issue':sys.argv[2]}))
"""
        p = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.root), self.task], timeout=120
        )
        self.assertEqual(p.returncode, 47)
        self.assertEqual(self.files[0].read_text(), "once")
        key = self.only()
        self.assertEqual(self.query("SELECT status FROM calls")[0]["status"], "UNKNOWN")
        self.files[0].unlink()
        self.api.return_value = DONE
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(False, "skip this one"))
        self.assertTrue(self.execute(self.agent(key, ui)).success)
        self.assertIn("UNKNOWN", ui.request_approval.call_args.args[0])
        self.assertFalse(self.files[0].exists())

    def test_rich_run_with_real_approval(self):
        from trae_agent.utils.cli.rich_console import ApprovalScreen, RichConsoleApp

        ui = RichCLIConsole()
        ui.set_initial_task(self.task)
        self.api.side_effect = [reply(self.risky), DONE]
        original = RichConsoleApp.run_async

        async def approve(pilot):
            for _ in range(100):
                if (
                    isinstance(pilot.app.screen, ApprovalScreen)
                    and getattr(pilot.app.focused, "id", None) == "decision"
                ):
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            await pilot.press("y", "enter")

        async def run(app):
            await original(app, headless=True, auto_pilot=approve)

        a = self.agent(console=ui)
        with patch.object(RichConsoleApp, "run_async", run):
            result = asyncio.run(asyncio.wait_for(a.run(self.task, self.args), 12))
        self.assertTrue(result.success)
        self.assertTrue((self.home / "outside").exists())

    def test_no_dispatch_if_approval_write_fails(self):
        self.api.return_value = reply(self.risky)
        old = Checkpoint.transition

        def fail(cp, pos, status, **kwargs):
            if status == "APPROVED":
                raise sqlite3.OperationalError("disk full")
            old(cp, pos, status, **kwargs)

        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        with (
            patch.object(Checkpoint, "transition", fail),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.execute(self.agent(console=ui))
        self.assertFalse((self.home / "outside").exists())
        self.assertEqual(self.store.get(self.only())["status"], "WAITING_APPROVAL")

    def test_modified_approval_target_cannot_run(self):
        self.api.return_value = reply(self.risky)
        ui = SimpleCLIConsole()
        a = self.agent(console=ui)

        async def swap(detail):
            ui.console_step_history[1].agent_step.tool_calls[0].arguments["path"] = str(
                self.files[0]
            )
            return True, ""

        ui.request_approval = swap
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            self.execute(a)
        self.assertFalse((self.home / "outside").exists())
        self.assertFalse(self.files[0].exists())

    def test_corrupt_checkpoint_stops_without_replaying(self):
        self.api.side_effect = [reply(self.edits[0]), RuntimeError("stop")]
        with self.assertRaises(RuntimeError):
            self.execute(self.agent())
        key = self.only()
        self.files[0].unlink()
        with self.store.transaction() as db:
            db.execute("UPDATE calls SET result=NULL")
        with self.assertRaisesRegex(ValueError, "missing result"):
            self.execute(self.agent(key))
        self.assertFalse(self.files[0].exists())
        self.assertEqual(self.api.call_count, 2)

    def test_closed_rich_prompt_stays_pending(self):
        from trae_agent.utils.cli.rich_console import RichConsoleApp

        async def test():
            ui = RichCLIConsole()
            ui.app = RichConsoleApp(ui)
            ui._is_running = True
            async with ui.app.run_test() as pilot:
                response = asyncio.create_task(ui.request_approval("Risk"))
                await pilot.pause()
                await pilot.press("ctrl+q")
                with self.assertRaises(EOFError):
                    await asyncio.wait_for(response, 3)

        asyncio.run(test())

    def test_managed_executor_cannot_skip_approval(self):
        a = self.agent()
        with self.assertRaises(PermissionError):
            asyncio.run(a.agent._tool_caller.parallel_tool_call([self.risky]))
        self.assertFalse((self.home / "outside").exists())

    def test_interactive_task_boundary(self):
        a = self.agent()
        self.api.side_effect = [DONE, DONE]
        first = self.execute(a)
        second = self.execute(a)
        self.assertNotEqual(first.task_id, second.task_id)
        items = self.api.call_args.args[0]
        self.assertEqual(items[3]["type"], "function_call_output")
        self.assertEqual(items[3]["call_id"], "end")

    def test_restore_without_trajectory_and_with_rotated_key(self):
        self.api.side_effect = [reply(self.risky), DONE]
        with self.assertRaises(EOFError):
            self.execute(self.agent())
        key = self.only()
        (self.home / "trace.json").unlink()
        self.cfg.write_text(CONFIG.replace("never-store-this-key", "rotated-secret"))
        runner = CliRunner()
        with runner.isolated_filesystem(temp_dir=self.home):
            res = runner.invoke(cli, ["resume", key], input="n\nreview\n")
        self.assertEqual(res.exit_code, 0, res.output)
        self.assertEqual(self.api.call_count, 2)
        self.assertNotIn(b"rotated-secret", self.store.path.read_bytes())

    def test_persistent_failure_does_not_start_uncommitted_tool(self):
        self.api.return_value = reply(self.risky)
        old = Checkpoint.transition

        def fail(cp, pos, status, **kwargs):
            if status == "RUNNING":
                raise sqlite3.OperationalError("disk full")
            old(cp, pos, status, **kwargs)

        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        with (
            patch.object(Checkpoint, "transition", fail),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.execute(self.agent(console=ui))
        self.assertFalse((self.home / "outside").exists())

    def test_docker_mount_verification(self):
        from trae_agent.agent.docker_manager import DockerManager

        with patch("docker.from_env"):
            manager = DockerManager("python:test", None, None, None, str(self.root))
            container = manager.client.containers.get.return_value
            container.status = "running"
            container.attrs = {
                "Mounts": [{"Destination": "/workspace", "RW": True, "Source": str(self.home)}]
            }
            with self.assertRaisesRegex(RuntimeError, "mount"):
                manager.reattach("previous")
            container.attrs["Mounts"][0]["Source"] = str(self.root)
            manager.reattach("previous")
            self.assertEqual(manager.container_id, "previous")

    def test_guard_workspace_commands_after_approval(self):
        self.files[0].write_text("one\ntwo", encoding="utf8", newline="\n")
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        commands = ["echo hi", "pwd", "cat a.txt", "rg -in TWO a.txt", "dir", "ls -la"]
        self.api.side_effect = [
            reply(ToolCall("bash", "script", {"command": "python check.py"})),
            reply(*(ToolCall("bash", str(i), {"command": c}) for i, c in enumerate(commands))),
            DONE,
        ]
        with patch(
            "trae_agent.tools.bash_tool.BashTool.execute", return_value=ToolExecResult()
        ) as shell:
            result = self.execute(self.agent(console=ui))
        self.assertTrue(result.success)
        shell.assert_awaited_once_with({"command": "python check.py"})
        ui.request_approval.assert_awaited_once()
        values = [r.result for r in result.steps[1].tool_results]
        self.assertEqual(values[:5], ["hi", str(self.root), "one\ntwo", "2:two", "a.txt"])
        self.assertIn("a.txt", values[5])

    def test_guard_literal_command_boundaries(self):
        policy = Policy(self.root)
        for command in (
            "echo %PATH%",
            "echo $(pwd)",
            "echo off",
            "echo hi > f",
            "ls && pwd",
            "pwd\nwhoami",
            "cat ../a",
            "cat a .env",
            "type secret.txt",
            "rg -n pass .",
            "cat *.py",
            "dir | sort",
            "python -m unittest",
            "chmod 777 a",
            "rm -f a",
        ):
            with self.subTest(command=command):
                self.assertNotEqual(policy.command(command, False).action, Decision.ALLOW)
        self.assertEqual(policy.command("pwd", True).action, Decision.ASK)
        self.assertEqual(policy.command("rm -rf /", False).action, Decision.DENY)
        self.assertEqual(
            Policy(self.root, docker=object()).command("pwd", False).action, Decision.ASK
        )
        self.assertEqual(
            Policy(self.root, external=["bash"])
            .check(ToolCall("bash", "external", {"command": "pwd"}))
            .action,
            Decision.ASK,
        )

    def test_guard_recovers_counts_and_pauses_before_fourth_request(self):
        def attempt(i):
            return ToolCall(
                "bash", str(i), {"command": " cat missing.txt " if i == 1 else "cat missing.txt"}
            )

        self.api.side_effect = [
            reply(attempt(1)),
            reply(attempt(2)),
            RuntimeError("network"),
            reply(attempt(3)),
            reply(attempt(4), self.edits[0]),
            DONE,
        ]
        with self.assertRaisesRegex(RuntimeError, "network"):
            self.execute(self.agent())
        key = self.only()
        result = self.execute(self.agent(key, SimpleCLIConsole()))
        self.assertEqual(result.agent_state, AgentState.PAUSED)
        self.assertIn("twice", result.steps[1].reflection)
        self.assertIn("suspended", result.steps[2].reflection)
        self.assertEqual([r.call_id for r in result.steps[-1].tool_results], ["4", "0"])
        self.assertEqual(
            self.query("SELECT status,phase FROM tasks"), [{"status": "PAUSED", "phase": "LLM"}]
        )
        self.assertEqual(
            [r["status"] for r in self.query("SELECT status FROM calls ORDER BY step,pos")],
            ["FAILED"] * 3 + ["SKIPPED"] * 2,
        )
        self.assertFalse(self.files[0].exists())
        self.assertFalse(self.query("SELECT * FROM approvals"))
        self.assertEqual(self.only(), key)
        result = self.execute(self.agent(key))
        self.assertTrue(result.success)
        self.assertEqual(len(result.steps), 5)
        self.assertFalse(self.files[0].exists())
        self.assertIn("Loop paused", str(self.api.call_args.args[0]))
        self.assertEqual(len(self.query("SELECT * FROM calls WHERE status='FAILED'")), 3)

    def test_guard_normalizes_errors_and_stops_before_approval(self):
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(True, ""))
        self.api.side_effect = [
            reply(ToolCall("bash", str(i), {"command": f"python check{i}.py"})) for i in range(4)
        ]
        errors = [
            ToolExecResult(error_code=1, error=f"codec can't decode byte 0x{n} in position {n}")
            for n in range(80, 83)
        ]
        with patch("trae_agent.tools.bash_tool.BashTool.execute", side_effect=errors) as shell:
            result = self.execute(self.agent(console=ui))
        self.assertEqual(shell.await_count, 3)
        self.assertEqual(ui.request_approval.await_count, 3)
        self.assertEqual(result.agent_state, AgentState.PAUSED)
        self.assertIn("Not executed", result.steps[-1].tool_results[0].error)

    def test_guard_allows_alternative_and_retry_after_progress(self):
        calls = [ToolCall("bash", str(i), {"command": "cat a.txt"}) for i in range(4)]
        self.api.side_effect = [
            reply(*calls[:3]),
            reply(self.edits[0]),
            reply(calls[3]),
            DONE,
        ]
        result = self.execute(self.agent())
        self.assertIn("suspended", result.steps[0].reflection)
        self.assertEqual(result.steps[2].tool_results[0].result, "changed")
        self.assertTrue(result.success)

    def test_guard_stops_five_distinct_failures_in_serial_batch(self):
        calls = [ToolCall("bash", f"read{i}", {"command": f"cat missing{i}.txt"}) for i in range(5)]
        self.api.side_effect = [reply(*calls, self.edits[0]), DONE]
        result = self.execute(self.agent())
        self.assertEqual(result.agent_state, AgentState.PAUSED)
        self.assertIn("Five tool failures", result.final_result)
        self.assertFalse(self.files[0].exists())
        self.assertEqual(len(result.steps[0].tool_results), 6)
        self.assertTrue(self.execute(self.agent(self.only())).success)
        self.assertFalse(self.files[0].exists())

    def test_guard_interrupt_after_third_failure_skips_serial_dependency(self):
        calls = [ToolCall("bash", f"read{i}", {"command": "cat missing.txt"}) for i in range(3)]
        self.api.side_effect = [reply(*calls, self.edits[0]), DONE]
        old = Checkpoint.transition

        def crash(cp, pos, status, **kwargs):
            old(cp, pos, status, **kwargs)
            if pos == 2 and status == "FAILED":
                raise KeyboardInterrupt

        with patch.object(Checkpoint, "transition", crash), self.assertRaises(KeyboardInterrupt):
            self.execute(self.agent())
        result = self.execute(self.agent(self.only()))
        self.assertTrue(result.success)
        self.assertFalse(self.files[0].exists())
        self.assertIn("suspended", result.steps[0].reflection)
        self.assertIn("Not executed", result.steps[0].tool_results[-1].error)
        self.assertEqual(self.api.call_count, 2)

    def test_guard_rich_pause_and_partial_skip_recovery(self):
        from trae_agent.utils.cli.rich_console import RichConsoleApp

        ui = RichCLIConsole()
        ui.set_initial_task(self.task)
        calls = [ToolCall("bash", f"read{i}", {"command": "cat missing.txt"}) for i in range(4)]
        self.api.side_effect = [reply(*calls[:3]), reply(calls[3], *self.edits), DONE]
        old = Checkpoint.transition
        original = RichConsoleApp.run_async

        def crash(cp, pos, status, **kwargs):
            old(cp, pos, status, **kwargs)
            if status == "SKIPPED":
                raise KeyboardInterrupt

        async def headless(app):
            await original(app, headless=True)

        with patch.object(Checkpoint, "transition", crash), self.assertRaises(KeyboardInterrupt):
            self.execute(self.agent())
        key = self.only()
        with patch.object(RichConsoleApp, "run_async", headless):
            agent = self.agent(key, ui)
            result = asyncio.run(asyncio.wait_for(agent.run(self.task, self.args), 12))
        self.assertEqual(result.agent_state, AgentState.PAUSED)
        self.assertEqual([r.call_id for r in result.steps[-1].tool_results], ["read3", "0", "1"])
        self.assertTrue(self.execute(self.agent(key)).success)
        self.assertFalse(any(p.exists() for p in self.files))
        self.assertEqual(self.api.call_count, 3)

    def test_guard_rejections_are_not_tool_failures(self):
        ui = SimpleCLIConsole()
        ui.request_approval = AsyncMock(return_value=(False, "choose a different command"))
        self.api.side_effect = [reply(self.risky) for _ in range(3)] + [reply(self.edits[0]), DONE]
        result = self.execute(self.agent(console=ui))
        self.assertTrue(result.success)
        self.assertEqual(ui.request_approval.await_count, 3)
        self.assertTrue(self.files[0].exists())
        self.assertFalse((self.home / "outside").exists())
        self.assertTrue(all(step.reflection is None for step in result.steps))
