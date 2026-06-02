"""
CLI Entry — 命令行交互入口

Provider-agnostic REPL: auto-detects provider from env vars.
Provider 无关的 REPL：从环境变量自动检测 Provider。
"""
import asyncio
import os
import sys
import time

# === 新增 prompt_toolkit 导入 ===
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
# ===============================

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from cc_mini_agent.config import Config
from cc_mini_agent.core.engine import Engine
from cc_mini_agent.core.hooks import HookContext, HookEvent, HookManager
from cc_mini_agent.integrations.mcp_client import MCPManager, MCPServerConfig
from cc_mini_agent.tools.mcp_resources import ListMcpResourcesTool, ReadMcpResourceTool
from cc_mini_agent.providers import PROVIDER_PRESETS
from cc_mini_agent.tools import get_default_tools
from cc_mini_agent.memory.memory import Memory
from cc_mini_agent.memory.dream import (
    DreamEngine, DreamConfig,
    create_dream_hook, create_session_record_hook,
)
from cc_mini_agent.memory.session_persistence import SessionPersistence

from dotenv import load_dotenv
load_dotenv()  # 这行代码会把 .env 文件里的内容加载到系统环境变量中

console = Console()


class AssistantStreamRenderer:
    'Render assistant text live, then either keep plain text or print Markdown.'

    def __init__(self, console: Console):
        self.console = console
        self.buffer = ''
        self.live: Live | None = None

    def _preview_renderable(self) -> Text:
        max_lines = max(8, self.console.height - 3)
        lines = self.buffer.splitlines()
        visible_lines = lines[-max_lines:] if len(lines) > max_lines else lines
        preview = chr(10).join(visible_lines)
        if self.buffer.endswith(chr(10)):
            preview += chr(10)

        return Text(preview)
    def append(self, content: str) -> None:
        if not content:
            return
        self.buffer += content
        renderable = self._preview_renderable()
        if self.live is None:
            self.live = Live(
                renderable,
                console=self.console,
                refresh_per_second=30,
                screen=True,
                transient=True,
                vertical_overflow='crop',
            )
            self.live.start()
        else:
            self.live.update(renderable, refresh=True)

    def _stop_live(self) -> None:
        if self.live is not None:
            self.live.stop()
            self.live = None

    def finish_plain(self) -> None:
        final_content = self.buffer
        self._stop_live()
        if final_content:
            self.console.print(Text(final_content))
        self.buffer = ''

    def render_final_markdown(self, content: str) -> None:
        final_content = content or self.buffer
        self._stop_live()
        if final_content:
            self.console.print(Markdown(final_content))
        self.buffer = ''


def _input_rule() -> str:
    return '-' * max(20, min(console.width - 1, 160))


def _build_prompt_message(session_persistence: SessionPersistence | None):
    'Render the static prompt chrome.'
    return FormattedText([
        ('class:input-rule', _input_rule() + chr(10)),
        ('', '> '),
    ])


def _build_bottom_toolbar(session_persistence: SessionPersistence | None):
    'Render dynamic session-note extraction status below the input area.'
    if not session_persistence:
        return FormattedText([])

    status_text = session_persistence.extraction_status_text
    if not status_text:
        return FormattedText([])

    spinner_frames = (chr(124), chr(47), chr(45), chr(92))
    frame = spinner_frames[int(time.time() * 8) % len(spinner_frames)]
    return FormattedText([
        ('class:session-status', f' {frame} {status_text}'),
    ])

async def _run_dream_with_status(dream_engine: DreamEngine) -> tuple[str, int]:
    'Run manual dream consolidation while showing elapsed time.'
    started_at = time.time()
    task = asyncio.create_task(dream_engine.run_force())

    with console.status(
        '[dim]💤 Running dream consolidation (0s)...[/dim]',
        spinner='dots',
    ) as status:
        while not task.done():
            elapsed = max(0, int(time.time() - started_at))
            status.update(
                f'[dim]💤 Running dream consolidation ({elapsed}s)...[/dim]'
            )
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
            except asyncio.TimeoutError:
                pass

    result = await task
    elapsed = max(0, int(time.time() - started_at))
    return result, elapsed


def _parse_args():
    """Parse CLI arguments / 解析命令行参数"""
    import argparse
    parser = argparse.ArgumentParser(
        prog="cc",
        description="cc_mini_agent — Python CLI Agent Framework",
    )
    parser.add_argument(
        "--language", type=str, default=None,
        help="Preferred language for agent responses (e.g. japanese, chinese, spanish). "
             "Also reads from CC_MINI_AGENT_LANGUAGE env var.",
    )
    parser.add_argument(
        "--provider", type=str, default=None,
        help="LLM provider override (openai, anthropic, gemini, minimax, etc.)",
    )
    parser.add_argument(
        "--model", type=str, default=None,
        help="Model override (e.g. gpt-4o, claude-sonnet-4-20250514)",
    )
    return parser.parse_args()


def _detect_config(args=None) -> Config:
    """Auto-detect provider from environment variables / 从环境变量自动检测 Provider
    User only needs to set ONE env var (e.g. MINIMAX_API_KEY) — we figure out the rest.
    """
    # Check each provider's env var in priority order
    priority = ["minimax", "openai", "anthropic", "gemini", "kimi", "deepseek", "qwen"]

    # If provider explicitly specified via CLI
    if args and args.provider:
        preset = PROVIDER_PRESETS.get(args.provider.lower())
        if preset:
            key = os.environ.get(preset["env_key"], "")
            return Config(provider=args.provider.lower(), api_key=key)

    for name in priority:
        preset = PROVIDER_PRESETS[name]
        env_key = preset["env_key"]
        key = os.environ.get(env_key, "")
        if key:
            return Config(provider=name, api_key=key)

    # No key found — show help
    console.print("[red]No API key found.[/red]\n")
    table = Table(title="Supported Providers / 支持的模型供应商", show_lines=True)
    table.add_column("Provider", style="cyan")
    table.add_column("Env Variable", style="yellow")
    table.add_column("Default Model", style="green")
    for name in priority:
        p = PROVIDER_PRESETS[name]
        table.add_row(name, p["env_key"], p["model"])
    console.print(table)
    console.print("\n[dim]Set one of the above env vars and try again.[/dim]")
    sys.exit(1)


async def repl():
    """Interactive REPL / 交互式会话"""
    args = _parse_args()
    config = _detect_config(args)

    # 只需要这一行，以后扩展只需改 JSON
    config.load_mcp_from_file("mcp_config.json")

    # Apply CLI overrides
    if args.language:
        config.language = args.language
    if args.model:
        config.model = args.model

    # Initialize tools
    tools = get_default_tools()

    # Initialize memory if enabled
    memory = None
    dream_engine = None
    session_persistence = None
    if config.feature("MEMORY"):
        memory = Memory(config.effective_memory_dir)
        session_persistence = SessionPersistence(config.cwd)
        memory_prompt = memory.build_prompt()
        config.append_system_prompt = memory_prompt

    # Initialize HookManager
    hook_manager = HookManager()

    # Initialize Dream engine + register hooks if enabled
    if config.feature("DREAM") and memory:
        dream_engine = DreamEngine(
            memory=memory,
            app_config=config,
        )
        # STOP hook: fire-and-forget dream trigger (maps to `void executeAutoDream()`)
        hook_manager.register(
            HookEvent.STOP,
            create_dream_hook(dream_engine),
            name="auto_dream",
            fire_and_forget=True,
        )
        # SESSION_END hook: increment session counter for Gate 2
        hook_manager.register(
            HookEvent.SESSION_END,
            create_session_record_hook(dream_engine),
            name="session_record",
        )

    # Initialize MCP if configured
    mcp_manager = None
    if config.feature("MCP") and config.mcp_servers:
        mcp_manager = MCPManager()
        
        # 遍历字典，将 key 作为 name 注入到配置中
        servers = []
        for name, s_config in config.mcp_servers.items():
            # 假设 MCPServerConfig 依然需要 name 字段
            servers.append(MCPServerConfig(name=name, **s_config))
            
        await mcp_manager.connect_all(servers)

        # --- P0 fix: inject MCP server instructions into system prompt ---
        mcp_instructions = mcp_manager.build_instructions_prompt()
        if mcp_instructions:
            existing = config.append_system_prompt or ""
            config.append_system_prompt = existing + "\n\n" + mcp_instructions if existing else mcp_instructions

    # Create engine with hook manager
    engine = Engine(
        config=config,
        tools=tools,
        memory=memory,
        hook_manager=hook_manager,
        session_persistence=session_persistence,
    )

    # Discover MCP tools + register MCP resource tools
    if mcp_manager:
        await mcp_manager.discover_tools_async(engine.registry)
        # --- P1 fix: register MCP resource tools ---
        engine.registry.register(ListMcpResourcesTool(mcp_manager=mcp_manager))
        engine.registry.register(ReadMcpResourceTool(mcp_manager=mcp_manager))

    tool_count = len(engine.registry.all())

    # Banner
    lang_display = f"Language: [bold]{config.language}[/bold] | " if config.language else ""
    console.print(Panel.fit(
        f"[bold cyan]cc_mini_agent[/bold cyan] — Python CLI Agent Framework\n"
        f"[dim]Provider: [bold]{config.provider}[/bold] | "
        f"Model: [bold]{config.effective_model}[/bold] | "
        f"Tools: {tool_count} | "
        f"{lang_display}"
        f"Memory: {'on' if config.feature('MEMORY') else 'off'} | "
        f"Dream: {'on' if config.feature('DREAM') and dream_engine else 'off'} | "
        f"Hooks: {sum(len(v) for v in hook_manager.list_hooks().values())}[/dim]",
        border_style="cyan",
    ))
    console.print("[dim]Type your message. /quit to exit, /tools to list, /reset to clear, /dream to consolidate, /hooks to inspect.[/dim]")
    console.print("[dim]Use [bold]Alt+Enter[/bold] to insert a newline. (使用 [bold]Alt+Enter[/bold] 换行)[/dim]\n")

    # === 新增：配置 prompt_toolkit 会话与快捷键 ===
    bindings = KeyBindings()

    @bindings.add('enter')
    def submit(event):
        """按下 Enter 直接提交"""
        event.current_buffer.validate_and_handle()

    
    @bindings.add('escape', 'enter') # 兼容配置：Alt+Enter (或按一下 Esc 再按 Enter) 也能换行
    def newline(event):
        """按下 Shift+Enter 或 Alt+Enter 插入换行符而不提交"""
        event.current_buffer.insert_text('\n')

    # 启用 multiline 模式支持多行渲染
    prompt_style = Style.from_dict({
        'input-rule': 'noinherit noreverse bold #7dd3fc',
        'session-status': 'noinherit noreverse bold #ff6b6b',
        'bottom-toolbar': 'noinherit noreverse',
        'bottom-toolbar.text': 'noinherit noreverse',
    })
    session = PromptSession(
        key_bindings=bindings,
        multiline=True,
        style=prompt_style,
    )
    exit_warning_shown = False
    # ==============================================

    try:
        while True:
            try:
                # === 修改：使用 session.prompt_async 替代 console.input ===
                # 原代码: user_input = console.input("[bold green]> [/bold green]")
                user_input = await session.prompt_async(
                    lambda: _build_prompt_message(session_persistence),
                    bottom_toolbar=lambda: _build_bottom_toolbar(session_persistence),
                    refresh_interval=0.125,
                )
                exit_warning_shown = False
                # ========================================================
            except (EOFError, KeyboardInterrupt):
                if session_persistence and session_persistence.is_extracting and not exit_warning_shown:
                    console.print(
                        '[yellow]Session notes are still being built in the background. Wait a moment before exiting.[/yellow]'
                    )
                    exit_warning_shown = True
                    continue
                break

            if not user_input.strip():
                continue

            console.print(_input_rule(), style='bold #7dd3fc')

            # Special commands
            if user_input.strip() == '/quit':
                if session_persistence and session_persistence.is_extracting:
                    console.print(
                        '[yellow]Session notes are still being built in the background. Wait a moment before quitting.[/yellow]'
                    )
                    continue
                break
            if user_input.strip() == "/reset":
                engine.reset()
                console.print("[dim]Conversation reset.[/dim]")
                continue
            if user_input.strip() == "/tools":
                for t in engine.registry.all():
                    console.print(f"  [cyan]{t.name}[/cyan] — {t.description[:60]}")
                continue
            if user_input.strip() == "/provider":
                console.print(f"  Provider: [cyan]{config.provider}[/cyan]")
                console.print(f"  Model: [cyan]{config.effective_model}[/cyan]")
                continue

            # /dream - manual dream consolidation
            if user_input.strip() == "/dream":
                if dream_engine:
                    result, elapsed = await _run_dream_with_status(dream_engine)
                    if result.startswith("Dream failed"):
                        style = "red"
                    elif result.startswith("Dream skipped"):
                        style = "yellow"
                    else:
                        style = "magenta"
                    console.print(f"  [{style}]{result}[/{style}] [dim]({elapsed}s)[/dim]")
                else:
                    console.print("[yellow]Dream not enabled. Set DREAM feature to True.[/yellow]")
                continue

            # /hooks — inspect registered hooks
            if user_input.strip() == "/hooks":
                hooks_info = hook_manager.list_hooks()
                if not hooks_info:
                    console.print("  [dim]No hooks registered.[/dim]")
                else:
                    for event_name, hooks_list in hooks_info.items():
                        console.print(f"  [cyan]{event_name}[/cyan]:")
                        for h in hooks_list:
                            mode = "🔥 fire-and-forget" if h['fire_and_forget'] else "🔒 sync"
                            console.print(
                                f"    [dim]• {h['name']} (priority={h['priority']}, {mode})[/dim]"
                            )
                continue

            # Run agent loop
            stream_renderer = AssistantStreamRenderer(console)
            async for event in engine.run(user_input):
                if event["type"] == "assistant_delta":
                    stream_renderer.append(event["content"])
                elif event["type"] == "assistant_message_end":
                    pass
                elif event["type"] == "final_answer":
                    stream_renderer.render_final_markdown(event["content"])
                elif event["type"] == "thinking_delta":
                    pass
                elif event["type"] == "thinking":
                    stream_renderer.finish_plain()
                    console.print(f"  [dim italic]💭 {_truncate(event['content'], 100)}[/dim italic]")
                elif event["type"] == "tool_call":
                    stream_renderer.finish_plain()
                    console.print(
                        f"  [yellow]⚡ {event['name']}[/yellow]"
                        f"[dim]({_truncate(str(event['arguments']), 80)})[/dim]"
                    )
                elif event["type"] == "tool_result":
                    stream_renderer.finish_plain()
                    output = _truncate(event["content"], 200)
                    console.print(f"  [dim]→ {output}[/dim]")
                elif event["type"] == "done":
                    stream_renderer.finish_plain()
                elif event["type"] == "partial":
                    stream_renderer.append(event["content"])
                    stream_renderer.finish_plain()
                elif event["type"] == "waiting":
                    stream_renderer.finish_plain()
                    console.print(f"  [dim]⏳ {event['content']}[/dim]")
                elif event["type"] == "worker_notification":
                    stream_renderer.finish_plain()
                    console.print(f"  [magenta]📨 Worker notification received[/magenta]")
                elif event["type"] == "error":
                    stream_renderer.finish_plain()
                    console.print(f"[red]Error: {event['content']}[/red]")

    finally:
        session_end_ctx = HookContext(
            messages=list(engine.messages),
            engine=engine,
        )
        await hook_manager.execute(HookEvent.SESSION_END, session_end_ctx)
        await hook_manager.shutdown()  # Wait for fire-and-forget tasks

        if mcp_manager:
            await mcp_manager.close()
        console.print("\n[dim]Bye![/dim]")


def _truncate(s: str, max_len: int) -> str:
    return s[:max_len] + "..." if len(s) > max_len else s


def main():
    asyncio.run(repl())


if __name__ == "__main__":
    main()
