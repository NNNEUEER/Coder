import asyncio
import contextlib
from enum import Enum

from trae_agent.utils.cli.cli_console import CLIConsole
from trae_agent.utils.config import AgentConfig, Config
from trae_agent.utils.trajectory_recorder import TrajectoryRecorder


class AgentType(Enum):
    TraeAgent = "trae_agent"


class Agent:
    def __init__(
        self,
        agent_type: AgentType | str,
        config: Config,
        trajectory_file: str | None = None,
        cli_console: CLIConsole | None = None,
        docker_config: dict | None = None,
        docker_keep: bool = True,
    ):
        if isinstance(agent_type, str):
            agent_type = AgentType(agent_type)
        self.agent_type: AgentType = agent_type

        # 启动日志记录
        if trajectory_file is not None:
            self.trajectory_file: str = trajectory_file
            self.trajectory_recorder: TrajectoryRecorder = TrajectoryRecorder(trajectory_file)
        else:
            # 自己生成一个日志文件
            self.trajectory_recorder = TrajectoryRecorder()
            self.trajectory_file = self.trajectory_recorder.get_trajectory_path()

        match self.agent_type:
            case AgentType.TraeAgent:
                if config.trae_agent is None:
                    raise ValueError("trae_agent_config is required for TraeAgent")
                from .trae_agent import TraeAgent

                self.agent_config: AgentConfig = config.trae_agent

                self.agent: TraeAgent = TraeAgent(# 构造Agent实例
                    self.agent_config, docker_config=docker_config, docker_keep=docker_keep
                )

                self.agent.set_cli_console(cli_console)

        if cli_console:
            if config.trae_agent.enable_lakeview:
                cli_console.set_lakeview(config.lakeview)
            else:
                cli_console.set_lakeview(None)

        self.agent.set_trajectory_recorder(self.trajectory_recorder)

    async def run(
        self,
        task: str,
        extra_args: dict[str, str] | None = None,
        tool_names: list[str] | None = None,
    ):
        # Preserve successful interactive history including the final task_done result.
        # Failed or interrupted requests may have partially modified the native history.
        previous = getattr(self.agent, "checkpoint", None)
        self.agent.new_task(task, extra_args, tool_names)
        if previous and not self.agent.resume_id:
            if previous.execution.success:
                self.agent.initial_messages[:0] = previous.messages
            else:
                self.agent.llm_client.set_chat_history([])

        if self.agent.cli_console:
            self.agent.cli_console.console_step_history.clear()
            self.agent.cli_console.agent_execution = None
            task_details = {
                "Task": task,
                "Model Provider": self.agent_config.model.model_provider.provider,
                "Model": self.agent_config.model.model,
                "Max Steps": str(self.agent_config.max_steps),
                "Trajectory File": self.trajectory_file,
                "Tools": ", ".join([tool.name for tool in self.agent.tools]),
            }
            if extra_args:
                for key, value in extra_args.items():
                    task_details[key.capitalize()] = value
            self.agent.cli_console.print_task_details(task_details)

        cli_console_task = (
            asyncio.create_task(self.agent.cli_console.start()) if self.agent.cli_console else None
        )

        try:
            if cli_console_task:
                await asyncio.sleep(0)
                if hasattr(self.agent.cli_console, "wait_ready"):
                    await self.agent.cli_console.wait_ready()
            execution = await self.agent.execute_task()
            if cli_console_task:
                await cli_console_task
            return execution
        finally:
            if cli_console_task and not cli_console_task.done():
                cli_console_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cli_console_task
