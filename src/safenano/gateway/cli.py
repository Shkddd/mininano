"""CLI 交互界面 — Rich + Prompt Toolkit"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Optional

import click
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.live import Live
from rich.spinner import Spinner

from safenano.agent.orchestrator import AgentContext, AgentOrchestrator
from safenano.config import get_config, load_config
from safenano.llm.provider import init_providers, list_providers, get_provider
from safenano.sandbox.docker_sandbox import init_sandbox, list_runtimes

console = Console()


@click.group()
@click.option("--config", "-c", default=None, help="配置文件路径")
def cli(config: Optional[str]):
    """SafeNano — 企业级安全 Agent 平台"""
    load_config(config)
    init_providers()
    init_sandbox()


@cli.command()
@click.option("--provider", "-p", default=None, help="LLM 提供者")
@click.option("--sandbox", "-s", default=None, help="沙箱运行时")
def chat(provider: Optional[str], sandbox: Optional[str]):
    """交互式对话"""
    cfg = get_config()

    # 选择 provider
    providers = list_providers()
    if not providers:
        console.print("[red]错误: 未配置任何 LLM Provider[/red]")
        return

    if provider and provider not in providers:
        console.print(f"[red]未知 provider: {provider}，可用: {', '.join(providers)}[/red]")
        return

    prov_name = provider or cfg.llm.default_provider
    prov = get_provider(prov_name)
    info = prov.info()

    # 选择沙箱
    runtimes = list_runtimes()
    if not runtimes:
        console.print("[yellow]警告: 无可用沙箱运行时[/yellow]")

    sbox = sandbox or (runtimes[0] if runtimes else None)
    if sbox and sbox not in runtimes:
        console.print(f"[red]未知沙箱: {sbox}，可用: {', '.join(runtimes)}[/red]")
        return

    # 创建会话
    session_id = str(uuid.uuid4())
    ctx = AgentContext(
        session_id=session_id,
        user_id="cli-user",
        provider=prov_name,
        model=info.model,
        system_prompt="你是一个安全的企业级 AI 助手。代码在隔离沙箱中执行。",
    )
    orchestrator = AgentOrchestrator(ctx)

    # 显示欢迎
    console.print()
    console.print(Panel.fit(
        f"[bold cyan]SafeNano[/bold cyan]    "
        f"LLM: [green]{prov_name}/{info.model}[/green]    "
        f"沙箱: [yellow]{sbox or '无'}[/yellow]    "
        f"协议: [dim]沙箱隔离 · RBAC · 审计[/dim]",
        border_style="cyan",
    ))
    console.print()

    # 启动沙箱
    if sbox:
        from safenano.sandbox.docker_sandbox import get_sandbox
        with console.status("[bold green]🔄 启动沙箱..."):
            sandbox_runner = get_sandbox(sbox)
            ctx.sandbox_id = asyncio.run(sandbox_runner.start(session_id))
        console.print(f"  ✅ 沙箱已就绪 [dim]{ctx.sandbox_id[:12]}...[/dim]")
        console.print()

    console.print("[dim]输入 /help 查看命令，/quit 退出[/dim]")
    console.print()

    while True:
        try:
            text = console.input("[bold blue]╰─❯ [/bold blue]")
        except (EOFError, KeyboardInterrupt):
            console.print()
            break

        if not text.strip():
            continue

        # 命令处理
        if text.startswith("/"):
            cmd = text[1:].strip().lower()
            if cmd in ("quit", "exit", "q"):
                break
            elif cmd == "help":
                _show_help()
            elif cmd.startswith("provider "):
                new_prov = cmd[9:].strip()
                if new_prov in providers:
                    ctx.provider = new_prov
                    ctx.model = get_provider(new_prov).info().model
                    console.print(f"  ✅ 切换到 provider: [green]{new_prov}[/green]")
                else:
                    console.print(f"  [red]未知 provider[/red]")
            elif cmd == "debug":
                console.print(f"  [dim]Session: {session_id}")
                console.print(f"  Provider: {ctx.provider}/{ctx.model}")
                console.print(f"  消息数: {len(ctx.messages)}")
                console.print(f"  沙箱: {ctx.sandbox_id}[/dim]")
            elif cmd == "clear":
                ctx.messages.clear()
                console.print("  ✅ 对话已清空")
            else:
                console.print(f"  [red]未知命令: /{cmd}[/red]")
            continue

        # 发送消息
        console.print()

        async def run_chat():
            last_content = ""
            with Live(console=console, refresh_per_second=10, vertical_overflow="visible") as live:
                full = ""
                async for chunk in orchestrator.run(text):
                    full += chunk
                    live.update(Markdown(full or "（思考中...）"))
            console.print()

        asyncio.run(run_chat())
        console.print()


@cli.command()
def providers():
    """列出已配置的 LLM 提供者"""
    table = Table(title="LLM Providers")
    table.add_column("名称", style="cyan")
    table.add_column("模型", style="green")
    table.add_column("上下文长度", style="yellow")
    table.add_column("工具调用", style="magenta")

    for name in list_providers():
        prov = get_provider(name)
        for model in prov.list_models():
            table.add_row(
                name,
                model.model,
                str(model.context_length),
                "✅" if model.supports_tools else "❌",
            )
    console.print(table)


@cli.command()
def sandboxes():
    """列出可用沙箱运行时"""
    runtimes = list_runtimes()
    table = Table(title="沙箱运行时")
    table.add_column("名称", style="cyan")
    table.add_column("状态", style="green")

    for r in runtimes:
        table.add_row(r, "✅ 就绪")
    console.print(table)


@cli.command()
@click.argument("message", nargs=-1)
@click.option("--provider", "-p", default=None, help="LLM 提供者")
def run(message: tuple[str, ...], provider: Optional[str]):
    """单次运行（非交互式）"""
    if not message:
        console.print("[red]请提供消息内容[/red]")
        return

    text = " ".join(message)
    prov_name = provider or get_config().llm.default_provider
    ctx = AgentContext(
        session_id=str(uuid.uuid4()),
        user_id="cli-user",
        provider=prov_name,
        model=get_provider(prov_name).info().model,
        system_prompt="",
    )
    orchestrator = AgentOrchestrator(ctx)

    async def _run():
        result = await orchestrator.run_sync(text)
        console.print(Markdown(result))

    asyncio.run(_run())


def _show_help():
    """显示 CLI 帮助"""
    table = Table(title="SafeNano CLI 命令")
    table.add_column("命令", style="cyan")
    table.add_column("说明", style="dim")

    table.add_row("/help", "显示此帮助")
    table.add_row("/quit, /exit, /q", "退出")
    table.add_row("/provider <name>", "切换 LLM 提供者")
    table.add_row("/clear", "清空对话历史")
    table.add_row("/debug", "显示会话调试信息")
    console.print(table)


if __name__ == "__main__":
    cli()
