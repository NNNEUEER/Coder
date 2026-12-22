# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates
# SPDX-License-Identifier: MIT

# 本文件主要定义了agent执行的一些执行信息，比如状态、步骤、完整执行结果、错误信息等

from dataclasses import dataclass
from enum import Enum

from trae_agent.tools.base import ToolCall, ToolResult
from trae_agent.utils.llm_clients.llm_basics import LLMResponse, LLMUsage

__all__ = [
    "AgentStepState",
    "AgentState",
    "AgentStep",
    "AgentExecution",
    "AgentError",
]


class AgentStepState(Enum):
    """可以理解成“当前步骤执行的记录”，
    但它不是严格意义上的流程节点或 DAG 节点。
    每次 LLM 请求及其工具调用都会生成一个 AgentStep"""

    THINKING = "thinking"
    CALLING_TOOL = "calling_tool"
    REFLECTING = "reflecting"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    RESTORING = "restoring"
    COMPLETED = "completed"
    ERROR = "error"


class AgentState(Enum):
    """更接近“一次完整任务执行的总账/运行报告”，而不是 plan。
    它记录原始任务、所有步骤、最终结果、token 消耗、耗时和成功状态。"""

    IDLE = "idle"#空闲状态
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    RESTORING = "restoring"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class AgentStep:#类似节点，记录agent目前的状态
    """
    **代表智能体执行流程中的单个步骤。**
    **用于跟踪状态、思考过程、工具调用交互、大模型返回结果，以及所有相关元数据与错误信息。**
    """

    step_number: int
    state: AgentStepState
    thought: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_results: list[ToolResult] | None = None
    llm_response: LLMResponse | None = None
    reflection: str | None = None
    error: str | None = None
    extra: dict[str, object] | None = None
    llm_usage: LLMUsage | None = None

    def __repr__(self) -> str:
        return (
            f"<AgentStep #{self.step_number} "
            f"state={self.state.name} "
            f"thought={repr(self.thought)[:40]}...>"
        )


@dataclass
class AgentExecution:
    """
    **封装一次智能体任务的完整执行过程。**
    **包含原始任务、全部中间步骤、最终结果、执行元数据以及执行成功状态。**
    """

    task: str
    steps: list[AgentStep]
    final_result: str | None = None
    success: bool = False
    total_tokens: LLMUsage | None = None
    execution_time: float = 0.0
    agent_state: AgentState = AgentState.IDLE
    task_id: str | None = None

    def __repr__(self) -> str:
        return f"<AgentExecution task={self.task!r} steps={len(self.steps)} success={self.success}>"


class AgentError(Exception):
    """
    **智能体相关异常的基类。**
    **用于标记执行失败、配置错误，或是大模型 / 工具的非预期行为。**
    """

    def __init__(self, message: str):
        self.message: str = message
        super().__init__(self.message)

    def __repr__(self) -> str:
        return f"<AgentError message={self.message!r}>"
