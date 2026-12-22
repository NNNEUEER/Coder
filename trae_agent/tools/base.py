# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates
# SPDX-License-Identifier: MIT

"""Base classes for tools and tool calling."""

import asyncio
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
from typing import TypeAlias, override

#TypeAlias: 类型别名
ParamSchemaValue: TypeAlias = str | list[str] | bool | dict[str, object]
Property: TypeAlias = dict[str, ParamSchemaValue]


class ToolError(Exception):
    """Base class for tool errors."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message: str = message


@dataclass
class ToolExecResult:
    """工具执行的中间结果。"""

    output: str | None = None
    error: str | None = None
    error_code: int = 0


@dataclass
class ToolResult:
    """工具执行的结果"""

    call_id: str
    name: str  # Gemini specific field
    success: bool
    result: str | None = None
    error: str | None = None
    id: str | None = None  # OpenAI-specific field

# 工具调用参数
ToolCallArguments = dict[str, str | int | float | dict[str, object] | list[object] | None]


@dataclass
class ToolCall:#应该是一个工具调用信息
    """Represents a parsed tool call."""

    name: str# 工具名
    call_id: str# 工具调用id
    arguments: ToolCallArguments = field(default_factory=dict)
    id: str | None = None

    @override
    def __str__(self) -> str:
        return f"ToolCall(name={self.name}, arguments={self.arguments}, call_id={self.call_id}, id={self.id})"


@dataclass
class ToolParameter:#调用工具所需要的参数
    """Tool parameter definition."""

    name: str
    type: str | list[str]
    description: str
    enum: list[str] | None = None
    items: dict[str, object] | None = None
    required: bool = True


class Tool(ABC):# 工具基类
    """Base class for all tools."""

    def __init__(self, model_provider: str | None = None):
        self._model_provider = model_provider

    @cached_property#首次执行之后缓存结果
    def model_provider(self) -> str | None:
        return self.get_model_provider()

    @cached_property
    def name(self) -> str:
        return self.get_name()

    @cached_property
    def description(self) -> str:
        return self.get_description()

    @cached_property
    def parameters(self) -> list[ToolParameter]:
        return self.get_parameters()

    def get_model_provider(self) -> str | None:
        """Get the model provider."""
        return self._model_provider

    @abstractmethod
    def get_name(self) -> str:
        """Get the tool name."""
        pass

    @abstractmethod
    def get_description(self) -> str:
        """Get the tool description."""
        pass

    @abstractmethod
    def get_parameters(self) -> list[ToolParameter]:
        """Get the tool parameters."""
        pass

    @abstractmethod
    async def execute(self, arguments: ToolCallArguments) -> ToolExecResult:
        """Execute the tool with given parameters."""
        pass

    def json_definition(self) -> dict[str, object]:#返回json格式的工具信息
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.get_input_schema(),
        }

    def get_input_schema(self) -> dict[str, object]:
        """Get the input schema for the tool."""
        schema: dict[str, object] = {
            "type": "object",
        }

        properties: dict[str, Property] = {}
        required: list[str] = []

        for param in self.parameters:
            param_schema: Property = {
                "type": param.type,
                "description": param.description,
            }

            # 适配 OpenAI 严格模式：所有参数必须放在 required 数组内。
            # 可选参数通过设置为 "nullable" 来满足规范要求。

            if self.model_provider == "openai":
                required.append(param.name)
                if not param.required:
                    current_type = param_schema["type"]
                    if isinstance(current_type, str):
                        param_schema["type"] = [current_type, "null"]
                    elif isinstance(current_type, list) and "null" not in current_type:
                        param_schema["type"] = list(current_type) + ["null"]
            elif param.required:
                required.append(param.name)

            if param.enum:
                param_schema["enum"] = param.enum

            if param.items:
                param_schema["items"] = param.items

            # For OpenAI, nested objects also need additionalProperties: false
            if self.model_provider == "openai" and param.type == "object":
                param_schema["additionalProperties"] = False

            properties[param.name] = param_schema

        schema["properties"] = properties#属性

        if len(required) > 0:
            schema["required"] = required#需要的参数

        # For OpenAI, the top-level schema needs additionalProperties: false
        if self.model_provider == "openai":
            schema["additionalProperties"] = False

        return schema

    async def close(self):
        """在任务结束前，确保完成工具资源的合理释放。"""
        return None  # Using "pass" will trigger a Ruff check error: B027


class ToolExecutor:
    """Tool executor that manages tool execution."""

    def __init__(self, tools: list[Tool], *, managed=False):
        self._tools = tools
        self._managed = managed
        self._approved_call = ContextVar("approved_tool_call", default=None)
        self._tool_map: dict[str, Tool] | None = None

    async def close_tools(self):
        """Ensure all tool resources are properly released."""
        tasks = [tool.close() for tool in self._tools if hasattr(tool, "close")]
        res = await asyncio.gather(*tasks)
        return res

    @contextmanager
    def approved(self, call: ToolCall, inspection=None):
        # Context-local so concurrent reads cannot use one another's grant.
        token = self._approved_call.set((call, inspection))
        try:
            yield
        finally:
            self._approved_call.reset(token)

    def verify_approval(self, call: ToolCall):
        grant = self._approved_call.get()
        if self._managed and (grant is None or grant[0] is not call):
            raise PermissionError("Agent tools must pass through the approval manager")
        return grant[1] if grant and grant[0] is call else None

    def refresh(self):
        self._tool_map = None

    def _normalize_name(self, name: str) -> str:
        """Normalize tool name by making it lowercase and removing underscores."""
        return name.lower().replace("_", "")

    @property
    def tools(self) -> dict[str, Tool]:
        if self._tool_map is None:
            self._tool_map = {self._normalize_name(tool.name): tool for tool in self._tools}
        return self._tool_map

    async def execute_tool_call(self, tool_call: ToolCall) -> ToolResult:
        """Execute a tool call."""
        inspection = self.verify_approval(tool_call)
        normalized_name = self._normalize_name(tool_call.name)
        if normalized_name not in self.tools:
            return ToolResult(
                name=tool_call.name,
                success=False,
                error=f"Tool '{tool_call.name}' not found. Available tools: {[tool.name for tool in self._tools]}",
                call_id=tool_call.call_id,
                id=tool_call.id,
            )

        tool = self.tools[normalized_name]

        try:
            tool_exec_result = (
                inspection.execute() if inspection else await tool.execute(tool_call.arguments)
            )
            return ToolResult(
                name=tool_call.name,
                success=tool_exec_result.error_code == 0,
                result=tool_exec_result.output,
                error=tool_exec_result.error,
                call_id=tool_call.call_id,
                id=tool_call.id,
            )
        except Exception as e:
            return ToolResult(
                name=tool_call.name,
                success=False,
                error=f"Error executing tool '{tool_call.name}': {str(e)}",
                call_id=tool_call.call_id,
                id=tool_call.id,
            )

    async def parallel_tool_call(self, tool_calls: list[ToolCall]) -> list[ToolResult]:
        """Execute tool calls in parallel"""
        return await asyncio.gather(*[self.execute_tool_call(call) for call in tool_calls])

    async def sequential_tool_call(self, tool_calls: list[ToolCall]) -> list[ToolResult]:
        """Execute tool calls in sequential"""
        return [await self.execute_tool_call(call) for call in tool_calls]
