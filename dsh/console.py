"""终端渲染层：把 agent 事件翻译成人能看的可视化输出。

agent 只负责 emit 事件，怎么显示完全由这里决定 —— 换成 Web 界面时只需要换掉这个文件。

排版约定（尽量不用右边界，窄终端下也不会折行）：
    ╭ 步骤 1
    │ ▸ web_search                       ← 调用
    │    query="..."  max_results=5      ← 参数（灰色缩进）
    │ ✓ 5 条结果 · 引擎 sogou · 0.72s    ← 观测
    ╰ 1.8s                               ← 本步耗时
"""

from __future__ import annotations

import json
import time
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from . import __version__
from .config import Settings

_theme = Theme(
    {
        "dsh.dim": "grey62",
        "dsh.faint": "grey42",
        "dsh.accent": "cyan",
        "dsh.tool": "magenta",
        "dsh.ok": "green",
        "dsh.err": "red",
        "dsh.warn": "yellow",
        "dsh.user": "bold cyan",
        "dsh.logo": "cyan",
    }
)

console = Console(theme=_theme, highlight=False)

# figlet 风格的 "dsh"，只占 6 行高，70 列终端也放得下
_LOGO = (
    "██████╗  ███████╗ ██╗  ██╗",
    "██╔══██╗ ██╔════╝ ██║  ██║",
    "██║  ██║ ███████╗ ███████║",
    "██║  ██║ ╚════██║ ██╔══██║",
    "██████╔╝ ███████║ ██║  ██║",
    "╚═════╝  ╚══════╝ ╚═╝  ╚═╝",
)


# ---------------------------------------------------------------- 小工具


def _fmt_seconds(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 10:
        return f"{seconds:.1f}s"
    return f"{seconds:.0f}s"


def _bar(ratio: float, width: int = 18) -> Text:
    """字符进度条：0.0 → 全空，1.0 → 全满。"""
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(ratio * width))
    color = "dsh.ok" if ratio < 0.6 else ("dsh.warn" if ratio < 0.85 else "dsh.err")
    bar = Text()
    bar.append("█" * filled, style=color)
    bar.append("░" * (width - filled), style="dsh.faint")
    return bar


def _fit(text: Text, width: int) -> Text:
    """按「显示宽度」截断。

    rich 的 Text.truncate 用的是 cell 宽度（中文算 2 列），
    而 len() 只数字符 —— 用 len 截中文会在窄终端里撑断右边框。
    """
    text.truncate(max(8, width), overflow="ellipsis")
    return text


# ---------------------------------------------------------------- 横幅


def print_banner(settings: Settings, backend: str, tools: list[str]) -> None:
    logo = Text("\n".join(_LOGO), style="dsh.logo")

    model = settings.model if backend != "mock" else "mock（不调模型）"
    info = Table.grid(padding=(0, 2))
    info.add_column(style="dsh.faint", no_wrap=True)
    info.add_column(style="dsh.dim", no_wrap=True)
    info.add_row("后端", backend)
    info.add_row("模型", model)
    info.add_row("Key", settings.masked_key)
    info.add_row("工具", " · ".join(tools))

    # 窄终端下 logo 和参数并排会挤，退回上下排版
    if console.width >= 72:
        body = Table.grid(padding=(0, 3))
        body.add_column()
        body.add_column(vertical="middle")
        body.add_row(logo, info)
    else:
        body = Group(logo, Text(""), info)

    hint = Text("输入问题开始　·　/help 看命令　·　/exit 退出", style="dsh.faint")
    console.print(
        Panel(
            Group(body, Text(""), hint),
            title=Text(f"dsh · DeepSeek Shell  v{__version__}", style="bold cyan"),
            border_style="cyan",
            padding=(0, 2),
            expand=False,
        )
    )


# ---------------------------------------------------------------- 命令面板


def print_help() -> None:
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="dsh.accent", no_wrap=True)
    table.add_column(style="")
    rows: list[tuple[str, str] | None] = [
        ("/help", "显示本帮助"),
        ("/tools", "列出工具及其参数"),
        ("/status", "会话状态：轮数、上下文占用、token"),
        ("/reset", "清空上下文，开始新话题"),
        ("/model", "查看当前后端与模型"),
        ("/exit", "退出（也可 Ctrl+D / Ctrl+C）"),
        None,
        ("直接提问", "agent 自己决定搜什么、抓哪个页面"),
        ("贴一个网址", "跳过搜索，直接抓正文"),
    ]
    for row in rows:
        if row is None:
            table.add_row("", "")
            continue
        table.add_row(row[0], row[1])
    console.print(Panel(table, title="命令", border_style="dsh.faint", padding=(0, 1)))


def print_tools(registry) -> None:
    for tool in registry.tools():
        params = tool.parameters.get("properties", {})
        required = set(tool.parameters.get("required", []))

        table = Table(
            box=box.SIMPLE_HEAD,
            show_edge=False,
            padding=(0, 1),
            header_style="dsh.faint",
            expand=False,
        )
        table.add_column("参数", style="dsh.accent", no_wrap=True)
        table.add_column("类型", style="dsh.faint", no_wrap=True)
        table.add_column("必填", style="dsh.warn" if required else "dsh.faint", no_wrap=True)
        table.add_column("说明", style="dsh.dim")

        for name, spec in params.items():
            table.add_row(
                name,
                str(spec.get("type", "any")),
                "是" if name in required else "—",
                str(spec.get("description", "")),
            )

        body = Group(Text(tool.description, style="dsh.dim"), Text(""), table)
        console.print(
            Panel(
                body,
                title=Text(tool.name, style="bold magenta"),
                border_style="dsh.faint",
                padding=(0, 1),
            )
        )


def print_tool_schemas(registry) -> None:
    """给需要看原始 schema 的场合（比如写报告时截图）。"""
    console.print_json(json.dumps(registry.schemas(), ensure_ascii=False, indent=2))


def print_status(status: dict[str, Any]) -> None:
    usage = status.get("usage") or {}
    chars = status.get("history_chars", 0)
    budget = status.get("budget") or 100_000
    ratio = chars / budget if budget else 0.0

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="dsh.faint", no_wrap=True)
    table.add_column(style="")

    table.add_row("后端", str(status.get("provider")))
    table.add_row("模型", str(status.get("model")))
    table.add_row("已完成轮次", str(status.get("turns")))
    table.add_row("消息数", f"{status.get('messages')} 条")

    ctx = Text()
    ctx.append_text(_bar(ratio))
    ctx.append(f"  {chars:,} / {budget:,} 字符", style="dsh.dim")
    ctx.append(f"  {ratio * 100:.0f}%", style="dsh.faint")
    table.add_row("上下文", ctx)

    tokens = Text()
    prompt = usage.get("prompt_tokens", 0)
    completion = usage.get("completion_tokens", 0)
    if prompt or completion:
        tokens.append(f"{prompt + completion:,}", style="bold")
        tokens.append(f"  (prompt {prompt:,} / completion {completion:,})", style="dsh.faint")
    else:
        tokens.append("0", style="dsh.faint")
        tokens.append("  (mock 模式不消耗 token)", style="dsh.faint")
    table.add_row("累计 token", tokens)

    table.add_row("工具", " · ".join(status.get("tools") or []))
    console.print(Panel(table, title="会话状态", border_style="dsh.faint", padding=(0, 1)))


def error(message: str, title: str = "出错了") -> None:
    console.print(
        Panel(
            Text(message, style="dsh.err"),
            title=Text(f"✗ {title}", style="bold red"),
            border_style="red",
            padding=(0, 1),
        )
    )


def warn(message: str) -> None:
    console.print(Text("▲ " + message, style="dsh.warn"))


# ---------------------------------------------------------------- 事件渲染


class EventRenderer:
    """把 agent 的事件流渲染成终端输出。可直接作为 Agent(emit=...) 的回调。"""

    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose
        self._status = None
        self._gutter_open = False
        self._step = 0
        self._step_t0 = 0.0
        self._step_calls = 0
        self._tool_t0 = 0.0
        self._tool_total = 0.0
        self._turn_t0: float | None = None
        self._turn_calls = 0

    def __call__(self, event: dict[str, Any]) -> None:
        handler = getattr(self, f"_on_{event.get('type')}", None)
        if handler is not None:
            handler(event)

    # ---------- 版式小工具 ----------

    def _open_gutter(self, step: int) -> None:
        if self._gutter_open:
            return
        line = Text("  ╭ ", style="dsh.faint")
        line.append(f"步骤 {step}", style="dsh.faint")
        console.print(line)
        self._gutter_open = True
        self._step_calls = 0
        self._tool_total = 0.0

    def _close_gutter(self) -> None:
        """收口当前步骤。

        单次工具时「本步耗时」几乎等于上面的工具耗时，重复显示只会制造噪音，
        因此只有一步调了多次工具、或模型思考占了明显时间才补这一行。
        """
        if not self._gutter_open:
            return
        elapsed = time.perf_counter() - self._step_t0
        thinking_gap = elapsed - self._tool_total
        line = Text("  ╰", style="dsh.faint")
        if self._step_calls > 1 or thinking_gap >= 0.5:
            line.append(f" 本步 {_fmt_seconds(elapsed)}", style="dsh.faint")
            if self._step_calls > 1:
                line.append(f" · 含模型思考 {_fmt_seconds(max(0.0, thinking_gap))}", style="dsh.faint")
        console.print(line)
        self._gutter_open = False
        self._step_calls = 0
        self._tool_total = 0.0

    # ---------- 各类事件 ----------

    def _on_thinking(self, event: dict[str, Any]) -> None:
        if event.get("phase") == "start":
            step = int(event.get("step") or 1)
            limit = event.get("limit")
            if self._turn_t0 is None:
                self._turn_t0 = time.perf_counter()
            self._close_gutter()
            self._step = step
            self._step_t0 = time.perf_counter()
            where = f"{step}/{limit}" if limit else str(step)
            self._status = console.status(f"[dsh.faint]思考中 · 第 {where} 步[/dsh.faint]", spinner="dots")
            self._status.start()
        elif self._status is not None:
            self._status.stop()
            self._status = None

    def _on_tool_call(self, event: dict[str, Any]) -> None:
        self._open_gutter(int(event.get("step") or self._step or 1))
        args = event.get("args") or {}
        self._tool_t0 = time.perf_counter()
        self._turn_calls += 1
        self._step_calls += 1

        head = Text("  │ ", style="dsh.faint")
        head.append("▸ ", style="dsh.tool")
        head.append(str(event.get("name")), style="bold magenta")
        console.print(head)

        # 参数按「主参数优先」排序：url/query 在最前，其余按字母序，
        # 否则模型每次给的 JSON 键序不同，同一工具的输出会忽上忽下。
        ordered = sorted(
            args.items(),
            key=lambda kv: (0 if kv[0] in ("url", "query", "text") else 1, str(kv[0])),
        )
        for key, value in ordered:
            text = " ".join(str(value).split())
            body = Text("  │   ", style="dsh.faint")
            body.append(str(key), style="dsh.accent")
            body.append("=", style="dsh.faint")
            value_text = Text(f'"{text}"', style="dsh.dim")
            # 前缀 6 列 + key + "=" + 两个引号，剩下的才是值能用的宽度
            _fit(value_text, console.width - 1 - 6 - len(str(key)) - 3)
            body.append_text(value_text)
            console.print(body)

    def _on_tool_result(self, event: dict[str, Any]) -> None:
        ok = event.get("ok", True)
        meta = event.get("meta") or {}
        elapsed = time.perf_counter() - self._tool_t0 if self._tool_t0 else 0.0
        self._tool_total += elapsed

        bits = []
        if "count" in meta:
            bits.append(f"{meta['count']} 条结果")
        if "engine" in meta:
            bits.append(f"引擎 {meta['engine'] or '-'}")
        if "chars" in meta:
            bits.append(f"{int(meta['chars']):,} 字符")
        if meta.get("truncated"):
            bits.append("已截断")

        line = Text("  │ ", style="dsh.faint")
        line.append("✓ " if ok else "✗ ", style="dsh.ok" if ok else "dsh.err")
        line.append(" · ".join(bits) if bits else ("完成" if ok else "失败"), style="dsh.dim")
        line.append(f" · {_fmt_seconds(elapsed)}", style="dsh.faint")
        console.print(line)

        preview = (event.get("content") or "").strip().splitlines()
        if self.verbose or not ok:
            for row in preview[:6]:
                item = Text("  │   ", style="dsh.faint")
                item.append(" ".join(row.split()), style="dsh.faint")
                console.print(_fit(item, console.width - 1))
            if ok and len(preview) > 6:
                more = Text("  │   ", style="dsh.faint")
                more.append(f"… 另有 {len(preview) - 6} 行", style="dsh.faint")
                console.print(more)

    def _on_assistant_note(self, event: dict[str, Any]) -> None:
        note = Text("  │ ", style="dsh.faint")
        note.append("◦ ", style="dsh.faint")
        note.append(str(event.get("text")), style="dsh.dim italic")
        console.print(note)

    def _on_tool_blocked(self, event: dict[str, Any]) -> None:
        self._close_gutter()
        warn(f"拦下重复调用 {event.get('name')}，已提示模型换策略")

    def _on_step_limit(self, event: dict[str, Any]) -> None:
        self._close_gutter()
        warn(f"已用完 {event.get('limit')} 步工具额度，强制收敛作答")

    def _on_compacted(self, event: dict[str, Any]) -> None:
        warn(f"上下文过长，已丢弃最早的 {event.get('dropped')} 条消息")

    def _on_reset(self, event: dict[str, Any]) -> None:
        console.print(Text("上下文已清空。", style="dsh.faint"))

    def _on_final(self, event: dict[str, Any]) -> None:
        self._close_gutter()
        console.print()
        console.print(Rule(title=Text("回答", style="dsh.faint"), style="grey30", align="left"))
        console.print(Markdown(str(event.get("text") or "")))

        # 本轮小结：步数 / 工具次数 / 耗时 / token
        console.print()
        footer = Text("  ")
        if self._turn_calls:
            bits = [f"{event.get('steps', self._step)} 步", f"{self._turn_calls} 次工具"]
        else:
            bits = ["直接作答"]
        if self._turn_t0 is not None:
            bits.append(_fmt_seconds(time.perf_counter() - self._turn_t0))
        usage = event.get("turn_usage") or {}
        total = usage.get("total_tokens")
        if isinstance(total, int) and total:
            bits.append(f"{total:,} tokens")
        footer.append(" · ".join(bits), style="dsh.faint")
        console.print(footer)
        console.print()

        self._turn_t0 = None
        self._turn_calls = 0
        self._step = 0


def render_answer(text: str) -> None:
    console.print()
    console.print(Rule(title=Text("回答", style="dsh.faint"), style="grey30", align="left"))
    console.print(Markdown(text))
    console.print()
