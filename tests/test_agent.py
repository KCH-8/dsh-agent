"""Agent 循环测试：用脚本化的假 provider，验证「工具 → 观测 → 收尾」的闭环。"""

from __future__ import annotations

from typing import Any

from dsh.agent import Agent
from dsh.config import Settings
from dsh.llm import AssistantTurn, ToolCall
from dsh.tools import Tool, ToolRegistry


class ScriptedProvider:
    """按预设顺序返回 AssistantTurn，并记录每次被调用时的入参。"""

    name = "scripted"

    def __init__(self, turns: list[AssistantTurn]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages, tools=None) -> AssistantTurn:
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if not self.turns:
            return AssistantTurn(content="（没有更多脚本）")
        return self.turns.pop(0)


def _registry(counter: dict[str, int]) -> ToolRegistry:
    def handler(text: str = "x", engine: str = "auto") -> tuple[str, dict]:
        counter["runs"] = counter.get("runs", 0) + 1
        return f"OBSERVE:{text}", {"count": 1}

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="假搜索",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}, "engine": {"type": "string"}},
                "required": ["text"],
            },
            handler=handler,
        )
    )
    return registry


def _agent(turns, *, max_steps: int = 4, counter=None, events=None) -> tuple[Agent, ScriptedProvider]:
    counter = counter if counter is not None else {}
    provider = ScriptedProvider(turns)
    agent = Agent(
        Settings(max_steps=max_steps, mock=True),
        provider=provider,
        registry=_registry(counter),
        emit=(events.append if events is not None else None),
    )
    return agent, provider


def test_tool_call_then_final_answer():
    events: list[dict] = []
    counter: dict[str, int] = {}
    agent, provider = _agent(
        [
            AssistantTurn(tool_calls=[ToolCall("call_1", "web_search", {"text": "爬虫"})]),
            AssistantTurn(content="最终回答：爬虫要注意频率。"),
        ],
        counter=counter,
        events=events,
    )

    answer = agent.run_turn("帮我查爬虫注意事项")

    assert answer == "最终回答：爬虫要注意频率。"
    assert counter["runs"] == 1

    # 历史结构：system → user → assistant(带 tool_calls) → tool → assistant
    roles = [m["role"] for m in agent.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert agent.messages[2]["tool_calls"][0]["function"]["name"] == "web_search"
    assert agent.messages[3]["tool_call_id"] == "call_1"
    assert agent.messages[3]["content"] == "OBSERVE:爬虫"

    kinds = [e["type"] for e in events]
    assert kinds == ["thinking", "thinking", "tool_call", "tool_result", "thinking", "thinking", "final"]
    assert events[2]["name"] == "web_search"
    assert events[3]["ok"] is True
    assert events[-1]["text"].startswith("最终回答")


def test_history_is_replayed_to_provider():
    _, provider = _agent(
        [
            AssistantTurn(tool_calls=[ToolCall("c1", "web_search", {"text": "x"})]),
            AssistantTurn(content="done"),
        ]
    )
    agent = Agent(
        Settings(max_steps=3, mock=True),
        provider=provider,
        registry=_registry({}),
    )
    agent.run_turn("hi")
    # 第二次调用时，模型应该能看到 tool 观测
    second_call_msgs = provider.calls[1]["messages"]
    assert any(m["role"] == "tool" and m["content"] == "OBSERVE:x" for m in second_call_msgs)


def test_step_limit_forces_final_answer_without_tools():
    events: list[dict] = []
    turns = [
        AssistantTurn(tool_calls=[ToolCall(f"c{i}", "web_search", {"text": f"q{i}"})]) for i in range(2)
    ] + [AssistantTurn(content="兜底总结")]
    agent, provider = _agent(turns, max_steps=2, events=events)

    answer = agent.run_turn("一直搜")

    assert answer == "兜底总结"
    assert len(provider.calls) == 3  # 2 次循环 + 1 次强制收尾
    assert provider.calls[-1]["tools"] is None
    assert any(e["type"] == "step_limit" for e in events)


def test_repeated_identical_call_is_blocked():
    events: list[dict] = []
    counter: dict[str, int] = {}
    same = {"text": "同一个词"}
    agent, _ = _agent(
        [
            AssistantTurn(tool_calls=[ToolCall("c1", "web_search", same)]),
            AssistantTurn(
                tool_calls=[
                    ToolCall("c2", "web_search", same),
                    ToolCall("c3", "web_search", same),
                    ToolCall("c4", "web_search", same),
                ]
            ),
            AssistantTurn(content="好了"),
        ],
        max_steps=4,
        counter=counter,
        events=events,
    )

    agent.run_turn("重复调用")

    # 前两次真执行；第 3、4 次参数完全相同，都被拦下
    assert counter["runs"] == 2
    assert [e["type"] for e in events].count("tool_blocked") == 2
    blocked = [e for e in events if e["type"] == "tool_blocked"][0]
    assert blocked["name"] == "web_search"


def test_tool_error_is_fed_back_not_raised():
    agent, _ = _agent(
        [
            AssistantTurn(tool_calls=[ToolCall("c1", "web_search", {})]),  # 缺必填参数
            AssistantTurn(content="换个问法"),
        ]
    )
    answer = agent.run_turn("触发参数错误")
    assert answer == "换个问法"
    tool_message = [m for m in agent.messages if m["role"] == "tool"][0]
    assert "缺少必填参数" in tool_message["content"]


def test_rollback_last_turn_removes_dangling_tool_calls():
    agent, _ = _agent([AssistantTurn(tool_calls=[ToolCall("c1", "web_search", {"text": "x"})])])
    agent.messages.append({"role": "user", "content": "被打断的问题"})
    agent.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]})
    assert agent.rollback_last_turn() is True
    assert [m["role"] for m in agent.messages] == ["system"]


def test_reset_keeps_system_prompt():
    agent, _ = _agent([AssistantTurn(content="ok")])
    agent.run_turn("hi")
    agent.reset()
    assert len(agent.messages) == 1
    assert agent.messages[0]["role"] == "system"


def test_events_carry_step_limit_and_turn_usage():
    """终端要显示「第 1/4 步」和「本轮 xxx tokens」，所以事件里必须带这两个字段。"""
    events: list[dict] = []
    agent, _ = _agent(
        [
            AssistantTurn(
                tool_calls=[ToolCall("c1", "web_search", {"text": "x"})],
                usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            ),
            AssistantTurn(
                content="好了",
                usage={"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340},
            ),
        ],
        max_steps=4,
        events=events,
    )

    agent.run_turn("查一下")

    thinking = [e for e in events if e["type"] == "thinking" and e["phase"] == "start"]
    assert thinking[0]["limit"] == 4

    final = [e for e in events if e["type"] == "final"][0]
    # 本轮增量 = 两次调用之和，不是累计值
    assert final["turn_usage"]["total_tokens"] == 460
    assert agent.usage_total["total_tokens"] == 460
