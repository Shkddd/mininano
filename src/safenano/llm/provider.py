"""LLM 提供者抽象层 — 支持任意 OpenAI 兼容接口 + Mock 模式"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from dataclasses import dataclass, field

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from safenano.config import get_config


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------

@dataclass
class LLMMessage:
    role: str  # system | user | assistant | tool
    content: str
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: Dict[str, Any]  # JSON Schema


@dataclass
class LLMResponse:
    content: str
    tool_calls: Optional[List[Dict[str, Any]]] = None
    usage: Dict[str, int] = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})
    model: str = ""
    finish_reason: str = "stop"


@dataclass
class LLMProviderInfo:
    name: str
    model: str
    context_length: int
    supports_tools: bool
    supports_vision: bool


# ---------------------------------------------------------------------------
# Provider Base
# ---------------------------------------------------------------------------

class LLMProvider:
    """LLM 提供者基类"""

    def __init__(self, name: str, config: Dict[str, Any]):
        self.name = name
        self.base_url = config.get("base_url", "")
        self.api_key = config.get("api_key", "")
        self.model = config.get("model", "deepseek-chat")
        self._models: List[Dict] = config.get("models", [])

    async def chat(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                   temperature: float = 0.7, max_tokens: int = 4096,
                   stream: bool = False) -> LLMResponse:
        """同步 chat 调用"""
        raise NotImplementedError

    async def chat_stream(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                          temperature: float = 0.7, max_tokens: int = 4096) -> AsyncGenerator[str, None]:
        """流式 chat 调用 — 逐 chunk yield text"""
        raise NotImplementedError

    def info(self) -> LLMProviderInfo:
        models = self._models or [{"name": self.model, "context_length": 32768, "supports_tools": True, "supports_vision": False}]
        m = models[0]
        return LLMProviderInfo(
            name=self.name,
            model=m["name"],
            context_length=m.get("context_length", 32768),
            supports_tools=m.get("supports_tools", True),
            supports_vision=m.get("supports_vision", False),
        )

    def list_models(self) -> List[LLMProviderInfo]:
        return [
            LLMProviderInfo(
                name=self.name,
                model=m["name"],
                context_length=m.get("context_length", 32768),
                supports_tools=m.get("supports_tools", True),
                supports_vision=m.get("supports_vision", False),
            )
            for m in self._models
        ]


# ---------------------------------------------------------------------------
# OpenAI 兼容实现（vLLM / DeepSeek API / OpenAI / 任何 OpenAI-compatible）
# ---------------------------------------------------------------------------

class OpenAICompatibleProvider(LLMProvider):
    """OpenAI 兼容 API 提供者 — 适用 vLLM、DeepSeek、OpenAI、AnythingLLM 等"""

    def _build_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _build_messages(self, messages: List[LLMMessage]) -> List[Dict[str, Any]]:
        result = []
        for msg in messages:
            entry: Dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.tool_calls:
                entry["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                entry["tool_call_id"] = msg.tool_call_id
            if msg.name:
                entry["name"] = msg.name
            result.append(entry)
        return result

    def _build_tools(self, tools: Optional[List[ToolDefinition]]) -> Optional[List[Dict]]:
        if not tools:
            return None
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError)),
    )
    async def chat(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                   temperature: float = 0.7, max_tokens: int = 4096,
                   stream: bool = False) -> LLMResponse:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        tool_schemas = self._build_tools(tools)
        if tool_schemas:
            body["tools"] = tool_schemas

        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(url, headers=self._build_headers(), json=body)
            resp.raise_for_status()
            data = resp.json()

        choice = data["choices"][0]
        msg = choice.get("message", {})
        tool_calls_raw = msg.get("tool_calls")
        tool_calls = None
        if tool_calls_raw:
            tool_calls = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]},
                }
                for tc in tool_calls_raw
            ]

        usage = data.get("usage", {})
        return LLMResponse(
            content=msg.get("content", "") or "",
            tool_calls=tool_calls,
            usage={
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            },
            model=data.get("model", self.model),
            finish_reason=choice.get("finish_reason", "stop"),
        )

    async def chat_stream(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                          temperature: float = 0.7, max_tokens: int = 4096) -> AsyncGenerator[str, None]:
        """流式 SSE 解析"""
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        tool_schemas = self._build_tools(tools)
        if tool_schemas:
            body["tools"] = tool_schemas

        async with httpx.AsyncClient(timeout=300.0) as client:
            async with client.stream("POST", url, headers=self._build_headers(), json=body) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content", "")
                    if content:
                        yield content


# ---------------------------------------------------------------------------
# Mock 提供者（开发/演示用，无需外部 LLM）
# ---------------------------------------------------------------------------

class MockProvider(LLMProvider):
    """模拟 LLM — 用于无外部依赖的开发与演示"""

    _mock_responses = [
        "你好！我是 SafeNano 安全 AI 助手。有什么可以帮你的？",
        "这是一个很好的问题！让我想想...\n\n从企业安全的角度，最佳实践是：\n1. 使用最小权限原则\n2. 所有操作都记录审计日志\n3. 敏感操作需要审批流程\n4. 代码执行在隔离沙箱中完成\n\nSafeNano 平台内置了这些能力。",
        "好的，我来帮你分析一下。\n\n根据当前上下文，我建议采取以下方案：\n\n**步骤 1：** 确认需求范围\n**步骤 2：** 评估安全影响\n**步骤 3：** 在沙箱中执行验证\n**步骤 4：** 记录审计日志\n\n需要我进一步深入某个步骤吗？",
        "我来执行这个任务。\n\n```python\n# 模拟安全执行环境\nresult = await sandbox.execute_code(\"\"\"\nimport platform\nprint(f'Python {platform.python_version()}')\nprint('系统信息:', platform.platform())\n\"\"\")\n```\n\n注意：这是 Mock 模式，实际部署时代码会在 Docker 隔离沙箱中安全执行。",
        "让我帮你查一下相关资料。\n\nSafeNano 的核心架构分四层：\n\n| 层级 | 职责 |\n|------|------|\n| Gateway | REST API / WebSocket / CLI |\n| Agent | 对话循环 & 工具编排 |\n| LLM | OpenAI 兼容接口抽象 |\n| Sandbox | Docker 隔离执行环境 |\n\n外加贯穿全局的 **安全层**（认证、RBAC、审计、审批）。",
        "完全理解你的意思。让我总结一下：\n\n✅ **安全沙箱** — 所有代码在 Docker 容器中隔离执行\n✅ **RBAC** — 4 级角色权限控制\n✅ **审计日志** — 所有操作都有迹可循\n✅ **审批流程** — 敏感操作需要管理员批准\n✅ **多 Provider** — 支持 vLLM / DeepSeek / OpenAI\n\n你可以试试在沙箱中运行代码，或者查看 CLI 帮助。",
    ]
    _idx = 0

    async def chat(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                   temperature: float = 0.7, max_tokens: int = 4096,
                   stream: bool = False) -> LLMResponse:
        """返回预设的模拟回复"""
        await asyncio.sleep(0.5)  # 模拟延迟
        resp = self._mock_responses[self._idx % len(self._mock_responses)]
        self.__class__._idx += 1
        return LLMResponse(
            content=resp,
            model=self.model,
            usage={"input_tokens": 50, "output_tokens": len(resp)},
            finish_reason="stop",
        )

    async def chat_stream(self, messages: List[LLMMessage], tools: Optional[List[ToolDefinition]] = None,
                          temperature: float = 0.7, max_tokens: int = 4096) -> AsyncGenerator[str, None]:
        """模拟流式输出 — 逐字吐出"""
        resp = self._mock_responses[self._idx % len(self._mock_responses)]
        self.__class__._idx += 1
        for char in resp:
            yield char
            await asyncio.sleep(0.02)  # 模拟文字逐个出现


# ---------------------------------------------------------------------------
# Provider 注册中心
# ---------------------------------------------------------------------------

_providers: Dict[str, LLMProvider] = {}


def init_providers() -> None:
    """从配置加载所有 LLM 提供者"""
    cfg = get_config()
    _providers.clear()
    for name, pcfg in cfg.llm.providers.items():
        if pcfg.type == "openai_compatible":
            _providers[name] = OpenAICompatibleProvider(name, pcfg.model_dump())
        elif pcfg.type == "mock":
            _providers[name] = MockProvider(name, pcfg.model_dump())


def get_provider(name: str | None = None) -> LLMProvider:
    """获取指定 provider（缺省返回 default_provider）"""
    if not _providers:
        init_providers()
    cfg = get_config()
    key = name or cfg.llm.default_provider
    if key not in _providers:
        raise ValueError(f"未知 LLM provider: {key}，可用: {list(_providers.keys())}")
    return _providers[key]


def list_providers() -> List[str]:
    return list(_providers.keys())
