# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates
# SPDX-License-Identifier: MIT

"""Base Agent class for LLM-based agents."""

import asyncio
import contextlib
import os
from abc import ABC, abstractmethod
from typing import Union

from trae_agent.agent.agent_basics import AgentExecution, AgentState, AgentStep, AgentStepState
from trae_agent.agent.docker_manager import DockerManager
from trae_agent.tools import tools_registry
from trae_agent.tools.base import Tool, ToolCall, ToolExecutor, ToolResult
from trae_agent.tools.ckg.ckg_database import clear_older_ckg
from trae_agent.tools.docker_tool_executor import DockerToolExecutor
from trae_agent.utils.cli import CLIConsole
from trae_agent.utils.config import AgentConfig, ModelConfig
from trae_agent.utils.llm_clients.llm_basics import LLMMessage, LLMResponse
from trae_agent.utils.llm_clients.llm_client import LLMClient
from trae_agent.utils.trajectory_recorder import TrajectoryRecorder


class BaseAgent(ABC):
    """Base class for LLM-based agents."""

    _tool_caller: Union[ToolExecutor, DockerToolExecutor]#是类型标注，表示这个属性可以保存这两种执行器之一。
    #它本身没有创建对象；实际赋值发生在 __init__ 的两个分支里：普通模式用 ToolExecutor，Docker 模式用 DockerToolExecutor

    def __init__(
        self, agent_config: AgentConfig, docker_config: dict | None = None, docker_keep: bool = True
    ):
        """Initialize the agent.
        Args:
            agent_config: 配置对象，包含模型参数及其他各项设置。
            docker_config: 用于 Docker 环境运行的配置.
        """
        self.agent_config = agent_config
        self.resume_id = None
        self.config_file = None
        self.console_type = "simple"
        self._llm_client = LLMClient(agent_config.model)
        self._model_config = agent_config.model
        self._max_steps = agent_config.max_steps
        self._initial_messages: list[LLMMessage] = []
        self._task: str = ""
        self._tools: list[Tool] = [
            tools_registry[tool_name](model_provider=self._model_config.model_provider.provider)
            for tool_name in agent_config.tools
        ]#感觉这像是实现了工具的注册机制，在列表里面装的是类，然后调用他们的构造函数初始化工具对象
        self.docker_keep = docker_keep
        self.docker_manager: DockerManager | None = None
        original_tool_executor = ToolExecutor(self._tools, managed=True)#把工具列表传入工具执行器
        self._local_executor = original_tool_executor
        if docker_config:
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            # tools_dir = os.path.join(project_root, 'tools')

            tools_dir = os.path.join(project_root, "dist")

            is_interactive_mode = False
            self.docker_manager = DockerManager(#应该是调用构造函数，具体细节待查
                image=docker_config.get("image"),
                container_id=docker_config.get("container_id"),
                dockerfile_path=docker_config.get("dockerfile_path"),
                docker_image_file=docker_config.get("docker_image_file"),
                workspace_dir=docker_config["workspace_dir"],
                tools_dir=tools_dir,
                interactive=is_interactive_mode,
            )
            self._tool_caller = DockerToolExecutor(#同docker_manager
                original_executor=original_tool_executor,
                docker_manager=self.docker_manager,
                docker_tools=["bash", "str_replace_based_edit_tool", "json_edit_tool"],
                host_workspace_dir=docker_config.get("workspace_dir"),
                container_workspace_dir=self.docker_manager.container_workspace,
            )
        else:
            self._tool_caller = original_tool_executor

        self._cli_console: CLIConsole | None = None

        # Trajectory recorder
        self._trajectory_recorder: TrajectoryRecorder | None = None#翻译过来是轨迹记录器？有待商议

        # CKG tool-specific: clear the older CKG databases
        clear_older_ckg()

    @property
    def llm_client(self) -> LLMClient:#翻译过来是LLM客户端，实现外部接口返回内部对象
        return self._llm_client

    @property
    def trajectory_recorder(self) -> TrajectoryRecorder | None:#翻译过来是轨迹记录器
        """Get the trajectory recorder for this agent."""
        return self._trajectory_recorder

    def set_trajectory_recorder(self, recorder: TrajectoryRecorder | None) -> None:
        """为此智能体设置轨迹记录器"""
        self._trajectory_recorder = recorder
        # LLM客户端也设置
        self._llm_client.set_trajectory_recorder(recorder)

    @property
    def cli_console(self) -> CLIConsole | None:
        """获取当前智能体的命令行控制台"""
        return self._cli_console

    def set_cli_console(self, cli_console: CLIConsole | None) -> None:
        """Set 当前智能体的命令行控制台."""
        self._cli_console = cli_console

    @property
    def tools(self) -> list[Tool]:
        """返回可用的工具."""
        return self._tools

    @property
    def task(self) -> str:
        """返回当前任务."""#我猜测应该是用户输入的任务，那种全局性质的
        return self._task

    @task.setter
    def task(self, value: str):
        """Set the current task of the agent."""
        self._task = value

    @property
    def initial_messages(self) -> list[LLMMessage]:#获得初始化的消息列表
        """Get the initial messages for the agent."""
        return self._initial_messages

    @property
    def model_config(self) -> ModelConfig:#应该是模型配置
        """Get the model config for the agent."""
        return self._model_config

    @property
    def max_steps(self) -> int:#最大步数
        """Get the maximum number of steps for the agent."""
        return self._max_steps

    @abstractmethod
    def new_task(
        self,
        task: str,
        extra_args: dict[str, str] | None = None,
        tool_names: list[str] | None = None,
    ):
        """Create a new task."""
        pass

    async def execute_task(
        self,
    ) -> AgentExecution:  # 应该是不断更新AgentExecution实例化的对象，丰富执行过程
        """Execute a task using the agent."""
        from trae_agent.checkpoint.session import Checkpoint
        from trae_agent.tools.approval import ApprovalManager

        with Checkpoint.open(self) as cp:
            self.checkpoint = cp
            cp.execution.task_id = cp.id
            if self.cli_console:
                self.cli_console.print(f"Task ID: {cp.id}")
            try:
                if self.allow_mcp_servers:
                    await self.initialise_mcp()
                self._local_executor.refresh()
                if self.docker_manager:
                    if cp.container:
                        self.docker_manager.reattach(cp.container)
                    self.docker_manager.start()
                cp.ready()
                self.approvals = ApprovalManager(cp, self._tool_caller)
                return await self._execute_steps(cp)
            finally:
                self.resume_id = None
                try:
                    await self._close_tools()
                finally:
                    with contextlib.suppress(Exception):
                        await self.cleanup_mcp_clients()
                    if self.docker_manager:
                        self.docker_manager.stop(keep=self.docker_keep or not cp.execution.success)

    async def _execute_steps(self, cp):
        execution = cp.execution
        step = cp.current
        messages = cp.messages
        step_number = cp.number
        execution.agent_state = AgentState.RUNNING
        try:
            while step_number <= self._max_steps:
                step = cp.current or AgentStep(
                    step_number=step_number, state=AgentStepState.THINKING
                )
                cp.current = None  # 初始化本次任务执行状态
                try:
                    messages = await self._run_llm_step(
                        step, messages, execution
                    )  # 当前步骤，上下文信息？？？本次任务全部执行信息
                    await self._finalize_step(  # 记录当前步骤
                        step, messages, execution
                    )  # record trajectory for this step and update the CLI console
                    if execution.agent_state in (AgentState.COMPLETED, AgentState.PAUSED):
                        break
                    step_number += 1
                except EOFError:
                    raise
                except Exception as error:
                    execution.agent_state = AgentState.ERROR
                    execution.final_result = str(error)
                    step.state = AgentStepState.ERROR
                    step.error = str(error)
                    self._record_handler(step, messages)
                    self._update_cli_console(step, execution)
                    raise
            if step_number > self._max_steps and not execution.success:
                execution.final_result = "Task execution exceeded maximum steps without completion."
                execution.agent_state = AgentState.ERROR
                cp.interrupt(execution.final_result)
        except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
            if execution.agent_state != AgentState.WAITING_APPROVAL:
                execution.agent_state = AgentState.PAUSED
                if step:
                    step.state = AgentStepState.PAUSED
            raise
        execution.execution_time = cp.elapsed
        self._update_cli_console(step, execution)
        return execution

    async def _close_tools(self):
        """Release tool resources, mainly about BashTool object."""
        if self._tool_caller:
            # Ensure all tool resources are properly released.
            res = await self._tool_caller.close_tools()
            return res

    async def _run_llm_step(  # 总而言之，这更像是一次任务循环
        self, step: "AgentStep", messages: list["LLMMessage"], execution: "AgentExecution"
    ) -> list["LLMMessage"]:  # 类名套双引号，表示避免立即查找 B
        if step.llm_response is None:
            step.state = AgentStepState.THINKING
            self._update_cli_console(step, execution)
            llm_response = self._llm_client.chat(messages, self._model_config, self._tools)
            step.llm_response = llm_response
            step.llm_usage = llm_response.usage
            step.tool_calls = llm_response.tool_calls
            self._update_llm_usage(llm_response, execution)
            self.checkpoint.received(step)
        else:
            llm_response = step.llm_response
        self._update_cli_console(step, execution)

        replies = await self._tool_call_handler(llm_response.tool_calls, step)
        if self.llm_indicates_task_completed(llm_response):
            # Mixed batches still owe every tool its reply before a new completion decision.
            if len(llm_response.tool_calls or []) > 1 or any(
                not result.success for result in step.tool_results or []
            ):
                return replies
            if self._is_task_completed(llm_response):
                execution.agent_state = AgentState.COMPLETED
                execution.final_result = llm_response.content
                execution.success = True
            else:
                replies.append(LLMMessage(role="user", content=self.task_incomplete_message()))
        return replies

    async def _finalize_step(  # 这是在处理一次test的结果？
        self, step: "AgentStep", messages: list["LLMMessage"], execution: "AgentExecution"
    ) -> None:
        step.state = AgentStepState.COMPLETED
        self.checkpoint.finish_step(step, messages)
        self._record_handler(step, messages)
        self._update_cli_console(step, execution)  # 更新终端界面
        execution.steps.append(step)  # 追加当前这一轮 AgentStep 的执行记录

    def reflect_on_result(self, tool_results: list[ToolResult]) -> str | None:
        """对工具执行结果进行复盘。可重写自定义反思逻辑。"""
        if len(tool_results) == 0:
            return None

        reflection = "\n".join(
            f"The tool execution failed with error: {tool_result.error}. Consider trying a different approach or fixing the parameters."
            for tool_result in tool_results
            if not tool_result.success
        )# 似乎只有tool_result.success为false的tool_result才会有字符串更新

        return reflection

    def llm_indicates_task_completed(self, llm_response: LLMResponse) -> bool:
        """Check if the LLM indicates that the task is completed. Override for custom logic."""
        completion_indicators = [# 任务完成可能有以下表现
            "task completed",
            "task finished",
            "done",
            "completed successfully",
            "finished successfully",
        ]

        response_lower = llm_response.content.lower()
        return any(indicator in response_lower for indicator in completion_indicators)

    def _is_task_completed(self, llm_response: LLMResponse) -> bool:  # pyright: ignore[reportUnusedParameter]
        """根据回复判断任务是否完成。可自定义逻辑重写."""#怎么什么逻辑都没有？怎么判断的任务完成？
        return True

    def task_incomplete_message(self) -> str:
        """Return a message indicating that the task is incomplete. Override for custom logic."""
        return "The task is incomplete. Please try again."

    @abstractmethod
    async def cleanup_mcp_clients(self) -> None:
        """Clean up MCP clients. Override in subclasses that use MCP."""
        pass

    def _update_cli_console(
        self, step: AgentStep | None = None, agent_execution: AgentExecution | None = None
    ) -> None:
        if self.cli_console:
            self.cli_console.update_status(step, agent_execution)#把当前步骤和历史执行信息写进终端

    def _update_llm_usage(self, llm_response: LLMResponse, execution: AgentExecution):
        if not llm_response.usage:
            return
        # 如果 execution.total_tokens 为空，则将其赋值为 llm_response.usage；否则累加
        # execution.total_tokens 不为空
        if not execution.total_tokens:
            execution.total_tokens = llm_response.usage
        else:
            execution.total_tokens += llm_response.usage

    def _record_handler(self, step: AgentStep, messages: list[LLMMessage]) -> None:
        if self.trajectory_recorder:#更新轨迹记录器
            self.trajectory_recorder.record_agent_step(
                step_number=step.step_number,
                state=step.state.value,
                llm_messages=messages,
                llm_response=step.llm_response,
                tool_calls=step.tool_calls,
                tool_results=step.tool_results,
                reflection=step.reflection,
                error=step.error,
            )

    async def _tool_call_handler(
        self, tool_calls: list[ToolCall] | None, step: AgentStep
    ) -> list[LLMMessage]:
        messages: list[LLMMessage] = []
        if not tool_calls or len(tool_calls) <= 0:
            messages = [
                LLMMessage(
                    role="user",
                    content="It seems that you have not completed the task.",
                )
            ]
            return messages

        step.state = AgentStepState.CALLING_TOOL #应该是在这里处理工具调用
        step.tool_calls = tool_calls
        self._update_cli_console(step)

        tool_results, instruction = await self.approvals.dispatch(
            step, self._model_config.parallel_tool_calls
        )
        step.tool_results = tool_results
        self._update_cli_console(step)
        for tool_result in tool_results:
            # Add tool result to conversation
            message = LLMMessage(role="user", tool_result=tool_result)
            messages.append(message)

        if instruction:
            messages.append(LLMMessage(role="user", content=instruction))
        detector = self.approvals.detector
        if detector.notice:
            step.reflection = detector.notice
            messages.append(LLMMessage(role="user", content=detector.notice))
            if detector.paused:
                execution = self.checkpoint.execution
                execution.agent_state = AgentState.PAUSED
                execution.final_result = (
                    f"{detector.notice} Resume with trae-cli resume {self.checkpoint.id}."
                )
            return messages

        reflection = self.reflect_on_result(tool_results)
        if reflection:
            step.state = AgentStepState.REFLECTING# 反思工具调用结果
            step.reflection = reflection

            # Display reflection
            self._update_cli_console(step)

            messages.append(LLMMessage(role="assistant", content=reflection))

        return messages
