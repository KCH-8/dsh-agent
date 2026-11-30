"""终端渲染层：把 agent 事件翻译成人能看的一行行输出。

agent 只负责 emit 事件，怎么显示完全由这里决定 ——
换成 Web 界面时，只需要换掉这个文件。
"""

from __future__ import annotations

import json
from typing import Any

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from . import __version__
from .config import Settings

_theme = Theme(
    {
        "dsh.dim": "grey62",
        "dsh.accent": "cyan",
        "dsh.tool": "magenta",
        "dsh.ok": "green",
        "dsh.err": "red",
        "dsh.user": "bold cyan",
    }
)

console = Console(theme=_theme, highlight=False)


def print_banner(settings: Settings, backend: str, tools: list[str]) -> None:
    title = Text("dsh", style="bold cyan")
    title.append(" · DeepSeek Shell", style="dsh.dim")
    title.append(f"  v{__version__}", style="dsh.dim")

    model_line = (
        f"[dsh.dim]后端[/dsh.dim] {backend}　"
        f"[dsh.dim]模型[/dsh.dim] {settings.model if backend != 'mock' else 'mock（不调模型）'}　"
        f"[dsh.dim]Key[/dsh.dim] {settings.masked_key}"
    )
    tools_line = "[dsh.dim]工具[/dsh.dim] " + "　".join(f"[dsh.tool]{name}[/dsh.tool]" for name in tools)

    body = Group(
        model_line,
        tools_line,
        Text("输入问题开始，/help 看命令，/exit 退出。", style="dsh.dim"),
    )
    console.print(Panel(body, title=title, border_style="cyan", padding=(0, 1)))


def print_help() -> None:
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="dsh.accent", no_wrap=True)
    table.add_column()
    rows = [
        ("/help", "显示本帮助"),
        ("/tools", "列出工具及其参数 schema"),
        ("/status", "查看会话状态（轮数、上下文长度、token 用量）"),
        ("/reset", "清空上下文，开始新话题"),
        ("/model", "查看当前后端与模型"),
        ("/exit", "退出（也可 Ctrl+D / Ctrl+C）"),
        ("", ""),
        ("直接输入问题", "agent 会自己决定搜什么、抓哪个页面"),
        ("贴一个网址", "会跳过搜索，直接抓正文"),
    ]
    for key, desc in rows:
        table.add_row(key, desc)
    console.print(Panel(table, title="命令", border_style="dsh.dim", padding=(0, 1)))


def print_tools(registry) -> None:
    for tool in registry.tools():
        params = tool.parameters.get("properties", {})
        required = set(tool.parameters.get("required", []))
        lines = [Text(tool.description, style="dsh.dim"), Text("")]
        for name, spec in params.items():
            flag = "必填" if name in required else "可选"
            line = Text("  • ", style="dsh.dim")
            line.append(name, style="dsh.accent")
            line.append(f" ({spec.get('type', 'any')}, {flag})", style="dsh.dim")
            line.append(f"  {spec.get('description', '')}", style="")
            lines.append(line)
        console.print(Panel(Group(*lines), title=f"[dsh.tool]{tool.name}[/dsh.tool]", border_style="dsh.dim", padding=(0, 1)))


def print_tool_schemas(registry) -> None:
    """给需要看原始 schema 的场合（比如写报告时截图）。"""
    console.print_json(json.dumps(registry.schemas(), ensure_ascii=False, indent=2))


def print_status(status: dict[str, Any]) -> None:
    usage = status.get("usage") or {}
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="dsh.dim", no_wrap=True)
    table.add_column()
    table.add_row("后端", str(status.get("provider")))
    table.add_row("模型", str(status.get("model")))
    table.add_row("已完成轮次", str(status.get("turns")))
    table.add_row("上下文消息数", str(status.get("messages")))
    table.add_row("上下文字符数", f"{status.get('history_chars', 0):,}")
    table.add_row(
        "累计 token",
        f"prompt {usage.get('prompt_tokens', 0):,} / completion {usage.get('completion_tokens', 0):,}",
    )
    table.add_row("工具", "、".join(status.get("tools") or []))
    console.print(Panel(table, title="会话状态", border_style="dsh.dim", padding=(0, 1)))


def error(message: str, title: str = "出错了") -> None:
    console.print(Panel(Text(message, style="dsh.err"), title=f"[dsh.err]{title}[/dsh.err]", border_style="red", padding=(0, 1)))


def warn(message: str) -> None:
    console.print(Text("! " + message, style="yellow"))


def _summarize_args(args: dict[str, Any], width: int = 46) -> str:
    parts = []
    for key, value in (args or {}).items():
        text = str(value).replace("\n", " ")
        if len(text) > width:
            text = text[: width - 1] + "…"
        parts.append(f"{key}={text}")
    return ", ".join(parts)


class EventRenderer:
    """把 agent 的事件流渲染成终端输出。可直接作为 Agent(emit=...) 的回调。"""

    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose
        self._status = None

    def __call__(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        handler = getattr(self, f"_on_{kind}", None)
        if handler is not None:
            handler(event)

    # ---------- 各类事件 ----------

    def _on_thinking(self, event: dict[str, Any]) -> None:
        if event.get("phase") == "start":
            label = "模型思考中" if event.get("step", 1) == 1 else f"模型思考中 · 第 {event.get('step')} 步"
            self._status = console.status(f"[dsh.dim]{label}…[/dsh.dim]", spinner="dots")
            self._status.start()
        elif self._status is not None:
            self._status.stop()
            self._status = None

    def _on_tool_call(self, event: dict[str, Any]) -> None:
        line = Text("  → ", style="dsh.dim")
        line.append(str(event.get("name")), style="bold magenta")
        line.append(f"({_summarize_args(event.get('args') or {})})", style="dsh.dim")
        console.print(line)

    def _on_tool_result(self, event: dict[str, Any]) -> None:
        ok = event.get("ok", True)
        meta = event.get("meta") or {}
        bits = []
        if "engine" in meta:
            bits.append(f"引擎 {meta['engine'] or '-'}")
        if "count" in meta:
            bits.append(f"{meta['count']} 条结果")
        if "chars" in meta:
            bits.append(f"{meta['chars']} 字符")
        if meta.get("truncated"):
            bits.append("已截断")
        line = Text("  ← ", style="dsh.dim")
        line.append("ok" if ok else "error", style="dsh.ok" if ok else "dsh.err")
        if bits:
            line.append(" · " + " · ".join(bits), style="dsh.dim")
        console.print(line)
        if self.verbose or not ok:
            preview = (event.get("content") or "").strip().splitlines()
            for row in preview[:6]:
                console.print(Text("    " + row, style="dsh.dim"))

    def _on_assistant_note(self, event: dict[str, Any]) -> None:
        console.print(Text("  " + str(event.get("text")), style="dsh.dim"))

    def _on_tool_blocked(self, event: dict[str, Any]) -> None:
        warn(f"拦下重复调用 {event.get('name')}，提示模型换策略")

    def _on_step_limit(self, event: dict[str, Any]) -> None:
        warn(f"已达到工具调用上限（{event.get('limit')} 步），强制收尾")

    def _on_compacted(self, event: dict[str, Any]) -> None:
        warn(f"上下文过长，已丢弃最早的 {event.get('dropped')} 条消息")

    def _on_reset(self, event: dict[str, Any]) -> None:
        console.print(Text("上下文已清空。", style="dsh.dim"))

    def _on_final(self, event: dict[str, Any]) -> None:
        console.print()
        console.print(Markdown(str(event.get("text") or "")))
        console.print()


def render_answer(text: str) -> None:
    console.print()
    console.print(Markdown(text))
    console.print()
