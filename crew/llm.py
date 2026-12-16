"""Model clients. Internally everything uses OpenAI-style messages and tool calls.

* OpenAICompat - OpenAI, llm-router, DeepSeek, Gemini, Groq, OpenRouter, Ollama, vLLM, Azure...
* Anthropic    - native Messages API, with tool-call translation
* ScriptedLLM  - deterministic fake for tests and the offline demo
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)

    def as_message(self) -> dict[str, Any]:
        m: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            m["tool_calls"] = [{"id": t.id, "type": "function", "function": {"name": t.name, "arguments": json.dumps(t.arguments)}}
                               for t in self.tool_calls]
        return m


class LLM:
    name = "llm"

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:  # pragma: no cover - interface
        raise NotImplementedError


class OpenAICompat(LLM):
    def __init__(self, base_url: str, model: str, api_key: str | None = None, timeout: float = 120):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self.api_key, self.timeout = model, api_key, timeout
        self.name = f"{model}@{base_url}"

    def chat(self, messages, tools):
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0.2}
        if tools:
            body["tools"] = tools
        r = httpx.post(self.url, json=body, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        msg = data["choices"][0]["message"]
        calls = []
        for tc in msg.get("tool_calls") or []:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_raw": tc["function"].get("arguments")}
            calls.append(ToolCall(tc.get("id") or uuid.uuid4().hex[:8], tc["function"]["name"], args))
        return Reply(msg.get("content") or "", calls, data.get("usage") or {})


class Anthropic(LLM):
    def __init__(self, model: str, api_key: str | None, max_tokens: int = 2048, timeout: float = 120):
        self.model, self.api_key, self.max_tokens, self.timeout = model, api_key, max_tokens, timeout
        self.name = f"{model}@anthropic"

    @staticmethod
    def convert(messages: list[dict]) -> tuple[str, list[dict]]:
        system, out = [], []

        def add(role, block):
            if out and out[-1]["role"] == role:
                out[-1]["content"].append(block)
            else:
                out.append({"role": role, "content": [block]})

        for m in messages:
            if m["role"] == "system":
                system.append(m["content"])
            elif m["role"] == "user":
                add("user", {"type": "text", "text": m["content"]})
            elif m["role"] == "assistant":
                if m.get("content"):
                    add("assistant", {"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    add("assistant", {"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                                      "input": json.loads(tc["function"]["arguments"] or "{}")})
            elif m["role"] == "tool":
                add("user", {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]})
        return "\n\n".join(system), out

    def chat(self, messages, tools):
        system, msgs = self.convert(messages)
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens, "messages": msgs}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                              "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}} for t in tools]
        r = httpx.post("https://api.anthropic.com/v1/messages", json=body, timeout=self.timeout,
                       headers={"x-api-key": self.api_key or "", "anthropic-version": "2023-06-01", "content-type": "application/json"})
        r.raise_for_status()
        data = r.json()
        text = "".join(b.get("text", "") for b in data["content"] if b["type"] == "text")
        calls = [ToolCall(b["id"], b["name"], b.get("input") or {}) for b in data["content"] if b["type"] == "tool_use"]
        u = data.get("usage") or {}
        return Reply(text, calls, {"prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0)})


class ScriptedLLM(LLM):
    """Each step is a function (messages, tool_names) -> Reply, or a Reply. Cycles the last step if it runs out."""

    def __init__(self, steps: list[Reply | Callable[[list[dict], list[str]], Reply]], name: str = "scripted"):
        self.steps, self.i, self.name, self.calls = steps, 0, name, []

    def chat(self, messages, tools):
        self.calls.append(list(messages))
        step = self.steps[min(self.i, len(self.steps) - 1)]
        self.i += 1
        names = [t["function"]["name"] for t in tools]
        return step(messages, names) if callable(step) else step


def call(_tool: str, /, **args) -> ToolCall:
    return ToolCall(uuid.uuid4().hex[:8], _tool, args)


def build(spec: dict[str, Any]) -> LLM:
    """From crew.yaml: {provider: anthropic|openai|router|ollama|..., model, base_url?, api_key_env?}"""
    provider = spec.get("provider", "openai")
    key = os.getenv(spec.get("api_key_env", "")) if spec.get("api_key_env") else None
    if provider == "anthropic":
        return Anthropic(spec["model"], key or os.getenv("ANTHROPIC_API_KEY"), spec.get("max_tokens", 2048))
    defaults = {"openai": "https://api.openai.com/v1", "router": "http://localhost:8080/v1", "ollama": "http://localhost:11434/v1",
                "deepseek": "https://api.deepseek.com/v1", "openrouter": "https://openrouter.ai/api/v1", "groq": "https://api.groq.com/openai/v1"}
    base = spec.get("base_url") or defaults.get(provider)
    if not base:
        raise ValueError(f"provider {provider!r} needs base_url")
    return OpenAICompat(base, spec.get("model", "auto"), key)
