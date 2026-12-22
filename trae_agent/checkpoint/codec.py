"""JSON only. Native provider history and unsent loop messages are distinct."""

import base64
import hashlib
import json
from dataclasses import fields
from pathlib import Path

from trae_agent.tools.base import ToolCall, ToolResult
from trae_agent.utils.llm_clients.llm_basics import LLMMessage, LLMResponse, LLMUsage


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def settings(agent, config_file=None, console_type="simple"):
    """Allowlist only. Never persist the provider object, URLs or MCP env/args."""
    cfg = agent.agent_config
    provider = cfg.model.model_provider
    return {
        "config_file": str(Path(config_file).resolve()) if config_file else None,
        "console_type": console_type,
        "provider": provider.provider,
        "endpoint": digest([provider.base_url, provider.api_version]),
        "model": {
            f.name: getattr(cfg.model, f.name)
            for f in fields(cfg.model)
            if f.name != "model_provider"
        },
        "max_steps": cfg.max_steps,
        "tools": cfg.tools,
        "allow_mcp_servers": cfg.allow_mcp_servers,
        "mcp_commands": digest(
            [
                (name, server.command, server.args, server.cwd)
                for name, server in cfg.mcp_servers_config.items()
                if name in cfg.allow_mcp_servers
            ]
        ),
        "enable_lakeview": getattr(cfg, "enable_lakeview", False),
        "docker": {
            k: v
            for k, v in (agent.docker_config or {}).items()
            if k
            in {"image", "container_id", "dockerfile_path", "docker_image_file", "workspace_dir"}
        },
        "docker_keep": agent.docker_keep,
        "must_patch": agent.must_patch,
        "patch_path": agent.patch_path,
        "base_commit": agent.base_commit,
    }


def native(llm):
    client = llm.client
    history = client.message_history
    if llm.provider.value == "google":
        # Gemini model parts can contain binary thought signatures.
        values = []
        for content in history:
            item = content.model_dump(mode="python", exclude_none=True)
            for part in item.get("parts", []):
                if "thought_signature" in part:
                    part["thought_signature"] = base64.b64encode(part["thought_signature"]).decode()
            values.append(item)
        return {"history": values, "system": client.system_instruction}
    system = getattr(client, "system_message", None)

    def convert(value):
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json", exclude_none=True)
        raise TypeError(f"Unsupported provider field {type(value)}")

    return {
        "history": json.loads(json.dumps(history, default=convert)),
        "system": system if isinstance(system, str) else None,
    }


def restore_native(llm, data):
    client = llm.client
    history = data["history"]
    if llm.provider.value == "google":
        from google.genai import types

        for item in history:
            for part in item.get("parts", []):
                if "thought_signature" in part:
                    part["thought_signature"] = base64.b64decode(part["thought_signature"])
        history = [types.Content.model_validate(item) for item in history]
        client.system_instruction = data["system"]
    elif llm.provider.value == "anthropic" and data["system"] is not None:
        client.system_message = data["system"]
    client.message_history = history


def response(raw):
    data = json.loads(raw)
    if data["usage"]:
        data["usage"] = LLMUsage(**data["usage"])
    if data["tool_calls"] is not None:
        data["tool_calls"] = [ToolCall(**item) for item in data["tool_calls"]]
    return LLMResponse(**data)


def pending(raw):
    messages = []
    for item in json.loads(raw):
        if item["tool_call"]:
            item["tool_call"] = ToolCall(**item["tool_call"])
        if item["tool_result"]:
            item["tool_result"] = ToolResult(**item["tool_result"])
        messages.append(LLMMessage(**item))
    return messages
