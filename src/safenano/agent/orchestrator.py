"""Agent 编排器 — 对话循环 + 工具调用 + 沙箱集成"""

from __future__ import annotations

import json
import uuid
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Tuple
from dataclasses import dataclass, field

from safenano.llm.provider import LLMMessage, LLMResponse, ToolDefinition, get_provider
from safenano.sandbox.docker_sandbox import get_sandbox, SandboxResult, SandboxFile


# ---------------------------------------------------------------------------
# 事件类型
# ---------------------------------------------------------------------------

class AgentEvent:
    """结构化 Agent 事件 — 供前端渲染"""
    type: str   # "text" | "tool_call" | "tool_result" | "sandbox_started" | "sandbox_file" | "done"


# ---------------------------------------------------------------------------
# 工具定义
# ---------------------------------------------------------------------------

_TOOL_REGISTRY: Dict[str, Callable] = {}
_TOOL_DEFINITIONS: Dict[str, ToolDefinition] = {}


def register_tool(name: str, description: str, parameters: Dict[str, Any]):
    """装饰器：注册 agent 工具"""
    def decorator(func: Callable):
        _TOOL_REGISTRY[name] = func
        _TOOL_DEFINITIONS[name] = ToolDefinition(
            name=name,
            description=description,
            parameters=parameters,
        )
        return func
    return decorator


def get_tools() -> List[ToolDefinition]:
    return list(_TOOL_DEFINITIONS.values())


def get_tool(name: str) -> Optional[Callable]:
    return _TOOL_REGISTRY.get(name)


async def execute_tool(name: str, args: Dict[str, Any]) -> str:
    """执行工具并返回结果字符串"""
    func = get_tool(name)
    if not func:
        return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)

    try:
        result = await func(**args)
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 内置工具
# ---------------------------------------------------------------------------

@register_tool(
    name="execute_code",
    description="在安全沙箱中执行 Python 代码并返回结果",
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "要执行的 Python 代码"},
            "timeout": {"type": "integer", "description": "超时秒数", "default": 30},
        },
        "required": ["code"],
    },
)
async def tool_execute_code(code: str, timeout: int = 30, sandbox_id: str | None = None) -> Dict[str, Any]:
    """在沙箱中执行代码"""
    if not sandbox_id:
        return {"error": "未指定沙箱，无法执行代码"}
    sandbox = get_sandbox()
    result = await sandbox.execute_code(sandbox_id, code, timeout=timeout)
    return {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exit_code,
        "success": result.success,
        "error": result.error,
    }


@register_tool(
    name="read_file",
    description="从沙箱读取文件内容",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径"},
        },
        "required": ["path"],
    },
)
async def tool_read_file(path: str, sandbox_id: str | None = None) -> Dict[str, Any]:
    if not sandbox_id:
        return {"error": "未指定沙箱"}
    sandbox = get_sandbox()
    content = await sandbox.read_file(sandbox_id, path)
    if content is None:
        return {"error": f"读取失败: {path}"}
    return {"content": content}


@register_tool(
    name="write_file",
    description="在沙箱中创建或写入文件",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径"},
            "content": {"type": "string", "description": "文件内容"},
        },
        "required": ["path", "content"],
    },
)
async def tool_write_file(path: str, content: str, sandbox_id: str | None = None) -> Dict[str, Any]:
    if not sandbox_id:
        return {"error": "未指定沙箱"}
    sandbox = get_sandbox()
    ok, abs_path = await sandbox.write_file(sandbox_id, path, content)
    if not ok:
        return {"error": f"写入失败: {path}"}
    return {"success": True, "path": path, "abs_path": abs_path}


@register_tool(
    name="install_packages",
    description="在沙箱中安装 Python 包",
    parameters={
        "type": "object",
        "properties": {
            "packages": {
                "type": "array",
                "items": {"type": "string"},
                "description": "要安装的包名列表",
            },
        },
        "required": ["packages"],
    },
)
async def tool_install_packages(packages: List[str], sandbox_id: str | None = None) -> Dict[str, Any]:
    if not sandbox_id:
        return {"error": "未指定沙箱"}
    sandbox = get_sandbox()
    result = await sandbox.install_packages(sandbox_id, packages)
    return {
        "stdout": result.stdout,
        "exit_code": result.exit_code,
        "success": result.success,
    }


# ---------------------------------------------------------------------------
# 会话上下文
# ---------------------------------------------------------------------------

@dataclass
class AgentContext:
    session_id: str
    user_id: str
    provider: str
    model: str
    system_prompt: str
    messages: List[LLMMessage] = field(default_factory=list)
    sandbox_id: Optional[str] = None
    tool_names: List[str] = field(default_factory=lambda: list(_TOOL_REGISTRY.keys()))

    def add_message(self, role: str, content: str, tool_calls: list | None = None,
                    tool_call_id: str | None = None, name: str | None = None):
        self.messages.append(LLMMessage(
            role=role, content=content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            name=name,
        ))


# ---------------------------------------------------------------------------
# Agent 编排器
# ---------------------------------------------------------------------------

class AgentOrchestrator:
    """核心对话循环 — LLM 调用 + 工具执行 + 沙箱管理"""

    def __init__(self, ctx: AgentContext):
        self.ctx = ctx
        self.provider = get_provider(ctx.provider)
        self.max_iterations = 30

    async def run_events(self, user_message: str) -> AsyncGenerator[dict, None]:
        """运行 Agent 循环，逐事件 yield 结构化数据
        
        事件类型:
        - {"type": "text", "content": "..."}
        - {"type": "tool_call", "name": "...", "args": {...}, "id": "..."}
        - {"type": "tool_result", "name": "...", "result": {...}}
        - {"type": "sandbox_started", "sandbox_id": "..."}
        - {"type": "done"}
        """
        ctx = self.ctx

        # 1. 确保沙箱已启动
        if not ctx.sandbox_id:
            try:
                sandbox = get_sandbox()
                ctx.sandbox_id = await sandbox.start(ctx.session_id)
                yield {"type": "sandbox_started", "sandbox_id": ctx.sandbox_id}
            except Exception as e:
                yield {"type": "sandbox_error", "error": str(e)}

        # 2. 添加用户消息
        ctx.add_message("user", user_message)
        yield {"type": "user_message", "content": user_message}

        # 3. 消息历史
        messages = self._prepare_messages(ctx)

        for iteration in range(self.max_iterations):
            # 调用 LLM
            tools = get_tools() if iteration < self.max_iterations - 1 else []

            response = await self.provider.chat(messages, tools=tools)

            # 输出 assistant 内容
            if response.content:
                yield {"type": "text", "content": response.content}

            # 处理工具调用
            if response.tool_calls:
                ctx.add_message("assistant", response.content or "",
                                tool_calls=response.tool_calls)

                for tc in response.tool_calls:
                    func_name = tc["function"]["name"]
                    try:
                        func_args = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError:
                        func_args = {}

                    # 注入 sandbox_id
                    if ctx.sandbox_id:
                        func_args["sandbox_id"] = ctx.sandbox_id

                    yield {"type": "tool_call", "name": func_name, "args": func_args, "id": tc["id"]}

                    # 执行工具
                    result = await execute_tool(func_name, func_args)
                    try:
                        parsed_result = json.loads(result)
                    except (json.JSONDecodeError, TypeError):
                        parsed_result = {"output": result}

                    yield {"type": "tool_result", "name": func_name, "result": parsed_result}

                    # 如果是写文件成功，额外发射 sandbox_file 事件
                    if func_name == "write_file" and isinstance(parsed_result, dict) and parsed_result.get("success"):
                        abs_path = parsed_result.get("abs_path", "")
                        yield {
                            "type": "sandbox_file",
                            "action": "created",
                            "path": parsed_result.get("path", ""),
                            "abs_path": abs_path,
                        }

                    ctx.add_message("tool", result,
                                    tool_call_id=tc["id"],
                                    name=func_name)

                # 更新 messages 并继续
                messages = self._prepare_messages(ctx)
            else:
                break  # 无工具调用 → 回复结束

        yield {"type": "done"}

    async def run(self, user_message: str) -> AsyncGenerator[str, None]:
        """保持向后兼容的文本流"""
        async for event in self.run_events(user_message):
            if event["type"] == "text":
                yield event["content"]

    async def run_sync(self, user_message: str) -> str:
        """非流式调用，直接返回完整回复"""
        parts = []
        async for chunk in self.run(user_message):
            parts.append(chunk)
        return "".join(parts)

    def _prepare_messages(self, ctx: AgentContext) -> List[LLMMessage]:
        """准备发送给 LLM 的消息列表（含 system prompt + 最近的上下文）"""
        system_msg = LLMMessage(role="system", content=(
            ctx.system_prompt or
            "你是一个安全的企业级 AI 助手。你在隔离沙箱中执行代码，保障数据安全。\n"
            "请使用工具完成任务，注意安全规范。\n\n"
            "可用工具:\n"
            "- execute_code: 在沙箱中运行 Python 代码\n"
            "- write_file: 在沙箱中创建文件\n"
            "- read_file: 从沙箱读取文件\n"
            "- install_packages: 安装 Python 包"
        ))

        recent = ctx.messages[-50:] if len(ctx.messages) > 50 else ctx.messages
        return [system_msg] + recent
