"""终端渲染测试：不联网、不调模型，只验证排版的几条硬约束。

重点是「窄终端不撑断」——富文本按 cell 宽度排版，中文算 2 列，
一旦用 len() 截断就会在 Windows 终端里把边框顶出去。
"""

from __future__ import annotations

import io

import pytest
from rich.cells import cell_len
from rich.console import Console

import dsh.console as screen
from dsh.config import Settings


@pytest.fixture()
def narrow(monkeypatch):
    """把模块级 console 换成写进内存、宽度只有 60 列的控制台。"""
    buffer = io.StringIO()
    fake = Console(file=buffer, width=60, no_color=True, highlight=False, theme=screen._theme)
    monkeypatch.setattr(screen, "console", fake)
    return buffer


def _lines(buffer: io.StringIO) -> list[str]:
    return [line for line in buffer.getvalue().splitlines() if line.strip()]


def _render(buffer: io.StringIO, events: list[dict], verbose: bool = False) -> list[str]:
    renderer = screen.EventRenderer(verbose=verbose)
    for event in events:
        renderer(event)
    return _lines(buffer)


def test_narrow_terminal_never_exceeds_width(narrow):
    long_url = "https://example.com/" + "a" * 200
    events = [
        {"type": "thinking", "phase": "start", "step": 1, "limit": 5},
        {"type": "thinking", "phase": "end", "step": 1},
        {"type": "tool_call", "name": "web_fetch", "args": {"url": long_url, "max_chars": 4000}, "step": 1},
        {
            "type": "tool_result",
            "name": "web_fetch",
            "ok": True,
            "content": "正文" * 100,
            "meta": {"chars": 12345, "truncated": True},
        },
        {"type": "final", "text": "## 结论\n\n抓到了。", "steps": 2, "turn_usage": {"total_tokens": 1200}},
    ]

    lines = _render(narrow, events)

    assert lines, "渲染层没有输出"
    for line in lines:
        assert cell_len(line) <= 60, f"这一行超出了 60 列：{line!r}"
    # 关键元素都在
    assert any("╭ 步骤 1" in line for line in lines)
    assert any("▸" in line and "web_fetch" in line for line in lines)
    assert any("╰" in line for line in lines)


def test_single_tool_step_does_not_repeat_step_time(narrow):
    """一步只调一次工具时，本步耗时≈工具耗时，再用一行重复只会制造噪音。"""
    lines = _render(
        narrow,
        [
            {"type": "thinking", "phase": "start", "step": 1, "limit": 4},
            {"type": "thinking", "phase": "end", "step": 1},
            {"type": "tool_call", "name": "web_search", "args": {"query": "x"}, "step": 1},
            {"type": "tool_result", "name": "web_search", "ok": True, "content": "ok", "meta": {"count": 2}},
            {"type": "final", "text": "答", "steps": 2},
        ],
    )
    close = [line for line in lines if "╰" in line][0]
    assert "本步" not in close
    assert close.strip() == "╰"


def test_multi_tool_step_reports_thinking_time(narrow):
    """并行/连续调多个工具时，模型思考占比才是用户关心的。"""
    events = [
        {"type": "thinking", "phase": "start", "step": 1, "limit": 4},
        {"type": "thinking", "phase": "end", "step": 1},
        {"type": "tool_call", "name": "web_search", "args": {"query": "a"}, "step": 1},
        {"type": "tool_result", "name": "web_search", "ok": True, "content": "ok", "meta": {"count": 1}},
        {"type": "tool_call", "name": "web_search", "args": {"query": "b"}, "step": 1},
        {"type": "tool_result", "name": "web_search", "ok": True, "content": "ok", "meta": {"count": 1}},
        {"type": "final", "text": "答", "steps": 2},
    ]
    lines = _render(narrow, events)
    close = [line for line in lines if "╰" in line][0]
    assert "本步" in close
    assert "含模型思考" in close


def test_footer_lists_steps_calls_and_tokens(narrow):
    events = [
        {"type": "thinking", "phase": "start", "step": 1, "limit": 4},
        {"type": "thinking", "phase": "end", "step": 1},
        {"type": "tool_call", "name": "web_search", "args": {"query": "爬虫"}, "step": 1},
        {"type": "tool_result", "name": "web_search", "ok": True, "content": "ok", "meta": {"count": 3}},
        {"type": "final", "text": "答完了", "steps": 1, "turn_usage": {"total_tokens": 880}},
    ]

    lines = _render(narrow, events)
    footer = [line for line in lines if "次工具" in line]
    assert footer, "没有输出本轮小结"
    assert "1 步" in footer[0]
    assert "1 次工具" in footer[0]
    assert "880 tokens" in footer[0]


def test_missing_turn_usage_hides_token_count(narrow):
    """mock 模式没有 usage，小结里不该出现 0 tokens 这种噪音。"""
    lines = _render(
        narrow,
        [
            {"type": "thinking", "phase": "start", "step": 1, "limit": 3},
            {"type": "thinking", "phase": "end", "step": 1},
            {"type": "final", "text": "完成", "steps": 1},
        ],
    )
    footer = [line for line in lines if "直接作答" in line][0]
    assert "token" not in footer


def test_no_tool_turn_reads_as_direct_answer(narrow):
    """没用工具时不该写「1 步 · 0 次工具」，那样像少了一半信息。"""
    lines = _render(
        narrow,
        [
            {"type": "thinking", "phase": "start", "step": 1, "limit": 3},
            {"type": "thinking", "phase": "end", "step": 1},
            {"type": "final", "text": "知道了", "steps": 1},
        ],
    )
    footer = [line for line in lines if "直接作答" in line][0]
    assert "0 次工具" not in footer


def test_failed_tool_prints_error_preview(narrow):
    lines = _render(
        narrow,
        [
            {"type": "thinking", "phase": "start", "step": 1, "limit": 3},
            {"type": "thinking", "phase": "end", "step": 1},
            {"type": "tool_call", "name": "web_fetch", "args": {"url": "https://x.test"}, "step": 1},
            {
                "type": "tool_result",
                "name": "web_fetch",
                "ok": False,
                "content": "目标站点服务端错误（521），可稍后重试",
                "meta": {},
            },
        ],
    )
    assert any("✗" in line for line in lines)
    # 失败时即使没开 --verbose 也要把原因打出来
    assert any("521" in line for line in lines)


def test_blocked_and_step_limit_are_warned(narrow):
    lines = _render(
        narrow,
        [
            {"type": "thinking", "phase": "start", "step": 1, "limit": 2},
            {"type": "thinking", "phase": "end", "step": 1},
            {"type": "tool_call", "name": "web_search", "args": {"query": "x"}, "step": 1},
            {"type": "tool_result", "name": "web_search", "ok": True, "content": "ok", "meta": {"count": 1}},
            {"type": "tool_blocked", "name": "web_search", "args": {"query": "x"}},
            {"type": "step_limit", "limit": 2},
            {"type": "final", "text": "收尾", "steps": 2},
        ],
    )
    assert any("拦下重复调用" in line for line in lines)
    assert any("强制收敛作答" in line for line in lines)


def test_banner_falls_back_to_stacked_layout(narrow):
    """60 列时 logo 和参数并排会挤成一团，必须退回上下排版。"""
    screen.print_banner(Settings(mock=True), "mock", ["web_search", "web_fetch"])
    lines = _lines(narrow)
    for line in lines:
        assert cell_len(line) <= 60, f"横幅超出宽度：{line!r}"
    assert any("DeepSeek Shell" in line for line in lines)
    assert any("web_search" in line for line in lines)


def test_status_bar_stays_inside_panel(narrow):
    screen.print_status(
        {
            "provider": "deepseek",
            "model": "deepseek-chat",
            "turns": 3,
            "messages": 9,
            "history_chars": 42000,
            "budget": 100000,
            "usage": {"prompt_tokens": 900, "completion_tokens": 120, "total_tokens": 1020},
            "tools": ["web_search", "web_fetch"],
        }
    )
    lines = _lines(narrow)
    for line in lines:
        assert cell_len(line) <= 60
    joined = "\n".join(lines)
    assert "42,000 / 100,000" in joined
    assert "42%" in joined
