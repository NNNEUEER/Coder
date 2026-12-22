"""Round trip the installed SDKs' own history types without external model calls."""

import json
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from trae_agent.checkpoint.codec import native, restore_native
from trae_agent.tools.base import ToolResult
from trae_agent.utils.llm_clients.llm_basics import LLMMessage
from trae_agent.utils.llm_clients.llm_client import LLMProvider

FAIL = ToolResult("call1", "example", False, error="Rejected", id="call1")
MSG = LLMMessage("user", tool_result=FAIL)


class ProviderHistory(unittest.TestCase):
    def restore(self, provider, client):
        llm = Obj(provider=LLMProvider(provider), client=client)
        raw = json.dumps(native(llm))
        client.message_history = []
        restore_native(llm, json.loads(raw))
        self.assertEqual(native(llm), json.loads(raw))
        return client.message_history

    def test_google(self):
        from google.genai import types

        from trae_agent.utils.llm_clients.google_client import GoogleClient

        c = object.__new__(GoogleClient)
        c.system_instruction = "system"
        c.message_history = [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(name="example", id="call1", args={"x": 1}),
                        thought_signature=b"\xff\x00",
                    )
                ],
            )
        ]
        values = self.restore("google", c)
        self.assertEqual(values[0].parts[0].thought_signature, b"\xff\x00")
        self.assertEqual(c.parse_tool_call_result(FAIL).function_response.id, "call1")

    def test_anthropic(self):
        from anthropic.types import ToolUseBlock

        from trae_agent.utils.llm_clients.anthropic_client import AnthropicClient

        c = object.__new__(AnthropicClient)
        c.system_message = "system"
        c.message_history = [
            {
                "role": "assistant",
                "content": [
                    ToolUseBlock(name="example", id="call1", input={"x": 1}, type="tool_use")
                ],
            }
        ]
        values = self.restore("anthropic", c)
        self.assertEqual(values[0]["content"][0]["input"], {"x": 1})
        result = c.parse_messages([MSG])[0]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertEqual(result["tool_use_id"], "call1")

    def test_chat_completions(self):
        from trae_agent.utils.llm_clients.openai_compatible_base import OpenAICompatibleClient

        for provider in ("openrouter", "azure", "doubao"):
            with self.subTest(provider=provider):
                c = object.__new__(OpenAICompatibleClient)
                c.message_history = [
                    {
                        "role": "assistant",
                        "content": "hi",
                        "tool_calls": [
                            {
                                "id": "call1",
                                "type": "function",
                                "function": {"name": "example", "arguments": "{}"},
                            }
                        ],
                    }
                ]
                self.restore(provider, c)
                self.assertEqual(c.parse_messages([MSG])[0]["tool_call_id"], "call1")

    def test_ollama(self):
        from ollama import Message

        from trae_agent.utils.llm_clients.ollama_client import OllamaClient

        c = object.__new__(OllamaClient)
        c.message_history = []
        c.trajectory_recorder = None
        msg = Message(
            role="assistant",
            content="text",
            tool_calls=[
                Message.ToolCall(
                    function=Message.ToolCall.Function(name="example", arguments={"x": 1})
                )
            ],
        )
        with patch.object(c, "_create_ollama_response", return_value=Obj(message=msg)):
            c.chat([LLMMessage("user", "task")], Obj(model="test", max_retries=0))
        values = self.restore("ollama", c)
        self.assertEqual(values[1]["tool_calls"][0]["function"]["arguments"], {"x": 1})
        self.assertEqual(c.parse_messages([MSG])[0]["role"], "tool")
