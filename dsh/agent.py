"""Agent 核心：一个 while 循环，把「模型 → 工具 → 观测 → 模型」串起来。

最小形态 = 没有规划器、没有记忆库、没有多 agent。
一轮对话里唯一的状态就是 messages 列表：
    system      固定人设与工具使用规则
    user        用户这句话
    assistant   模型的决定（可能带 tool_calls）
    tool        工具返回的观测
    ...         重复，直到模型不再要工具
"""

from __future__ import annotations

import json
from typing import Any, Callable

from .config import Settings
from .llm import AssistantTurn, Provider, build_provider
from .tools import ToolRegistry, build_registry

SYSTEM_PROMPT = """你是 dsh（DeepSeek Shell），一个跑在命令行里的最小形态智能体。

# 你的能力
你只有两个工具，都用于获取外部信息：
- web_search：按关键词搜索网页，返回标题、链接、摘要。
- web_fetch：抓取一个网址，返回清洗后的正文。

# 工作方式
1. 遇到需要事实、数据、时效性信息的问题：先 web_search 定位来源，再对最有价值的 1-2 条链接 web_fetch 读正文。
2. 一次只调用一个工具，看清返回结果再决定下一步，不要凭猜测连续盲调。
3. 用户直接给了网址，就跳过搜索直接 web_fetch。
4. 工具报错时换策略（换关键词、换来源、改用已知信息），不要原样重试同一个失败调用。
5. 全部信息到手就停止调用工具，直接作答。

# 回答规范
- 用简体中文回答，先用一两句话给结论，再展开要点。
- 引用了网页内容时，用 [1] [2] 标注，并在末尾列出来源标题与 URL。
- 不编造链接、数字、日期。工具没拿到就明确说「没有检索到」，并说明你查了什么。
- 保持紧凑：除非用户要求，不要长篇大论，也不要复述工具返回的原文。
"""

Event = dict[str, Any]
Emitter = Callable[[Event], None]

# 单条工具观测回灌给模型时的字符上限（防止一次抓取撑爆上下文）
MAX_TOOL_CONTENT = 12000
# 历史消息总字符软上限，超过后从最早的对话开始丢弃
HISTORY_CHAR_BUDGET = 100_000


class Agent:
    """一次 dsh 会话。run_turn 执行一轮完整的「用户输入 → 最终回答」。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        provider: Provider | None = None,
        registry: ToolRegistry | None = None,
        emit: Emitter | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.provider = provider or build_provider(self.settings)
        self.registry = registry or build_registry(self.settings)
        self._emit_cb = emit
        self.system_prompt = system_prompt or SYSTEM_PROMPT
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        self.usage_total: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.turns = 0

    # ---------- 事件 ----------

    def emit(self, kind: str, **data: Any) -> None:
        if self._emit_cb is not None:
            self._emit_cb({"type": kind, **data})

    # ---------- 会话管理 ----------

    def reset(self) -> None:
        """清空上下文，保留 system prompt。"""
        self.messages = [{"role": "system", "content": self.system_prompt}]
        self.turns = 0
        self.emit("reset")

    @property
    def history_chars(self) -> int:
        return sum(len(str(message.get("content") or "")) for message in self.messages)

    def rollback_last_turn(self) -> bool:
        """中断保护：把最近一轮（含未回填的工具调用）从历史里摘掉。

        否则下一轮请求会带着「assistant 要调工具、但没有 tool 结果」的残缺结构，
        API 会直接报 400。
        """
        last_user = None
        for index in range(len(self.messages) - 1, 0, -1):
            if self.messages[index].get("role") == "user":
                last_user = index
                break
        if last_user is None:
            return False
        del self.messages[last_user:]
        self.turns = max(0, self.turns - 1)
        return True

    # ---------- 主循环 ----------

    def run_turn(self, user_text: str | list[dict[str, Any]]) -> str:
        """跑一轮。user_text 可以是纯文本，也可以是带图片的多模态 content 数组。"""
        content: Any = user_text
        if isinstance(user_text, str):
            text = user_text.strip()
            if not text:
                raise ValueError("输入不能为空")
            content = text
        elif not user_text:
            raise ValueError("输入不能为空")

        self.messages.append({"role": "user", "content": content})
        self.turns += 1

        repeated: dict[tuple[str, str], int] = {}
        max_steps = max(1, self.settings.max_steps)
        usage_before = dict(self.usage_total)

        for step in range(1, max_steps + 1):
            self.emit("thinking", phase="start", step=step, limit=max_steps)
            try:
                turn = self.provider.chat(self.messages, self.registry.schemas())
            finally:
                self.emit("thinking", phase="end", step=step)

            self._merge_usage(turn)

            # 没有工具调用 = 本轮结束
            if not turn.tool_calls:
                answer = turn.content or "（模型没有返回内容，请重试或换个问法）"
                self.messages.append({"role": "assistant", "content": answer})
                self._compact()
                self.emit(
                    "final",
                    text=answer,
                    steps=step,
                    turn_usage=_usage_delta(self.usage_total, usage_before),
                )
                return answer

            self.messages.append(self._assistant_message(turn))
            if turn.content:
                # 有些模型会「边说边调」，这里的旁白也展示出来
                self.emit("assistant_note", text=turn.content)

            for call in turn.tool_calls:
                signature = (call.name, json.dumps(call.arguments, ensure_ascii=False, sort_keys=True))
                repeated[signature] = repeated.get(signature, 0) + 1
                if repeated[signature] > 2:
                    observation = (
                        f"你已经用相同参数调用过 {call.name} 两次，结果不会变。"
                        "请换关键词、换链接，或直接用现有信息回答。"
                    )
                    self.emit("tool_blocked", name=call.name, args=call.arguments)
                    self.messages.append(
                        {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": observation}
                    )
                    continue

                self.emit("tool_call", name=call.name, args=call.arguments, step=step)
                result = self.registry.run(call.name, call.arguments)
                self.emit(
                    "tool_result",
                    name=call.name,
                    ok=result.ok,
                    content=result.content,
                    meta=result.meta,
                )
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": _clip(result.content, MAX_TOOL_CONTENT),
                    }
                )

        # 步数用尽：强制收尾，避免用户对着一个半截的循环干等
        self.emit("step_limit", limit=max_steps)
        self.messages.append(
            {
                "role": "user",
                "content": (
                    f"（系统提示：本轮已用完 {max_steps} 次工具调用额度。"
                    "请只依据上面的观测直接给出最终回答，不要再请求任何工具；"
                    "信息不足的部分明确说明缺什么。）"
                ),
            }
        )
        turn = self.provider.chat(self.messages, None)
        self._merge_usage(turn)
        answer = turn.content or f"已达到 {max_steps} 步工具调用上限，且模型没有给出收尾回答。"
        self.messages.append({"role": "assistant", "content": answer})
        self._compact()
        self.emit(
            "final",
            text=answer,
            steps=max_steps,
            turn_usage=_usage_delta(self.usage_total, usage_before),
        )
        return answer

    # ---------- 内部工具 ----------

    @staticmethod
    def _assistant_message(turn: AssistantTurn) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": turn.content or ""}
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": call.raw_arguments or json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in turn.tool_calls
        ]
        return message

    def _merge_usage(self, turn: AssistantTurn) -> None:
        for key in self.usage_total:
            value = turn.usage.get(key)
            if isinstance(value, int):
                self.usage_total[key] += value

    def _compact(self) -> None:
        """上下文超预算时，从最早的一轮对话开始丢弃（在 user 边界切，保证工具消息成对）。"""
        while self.history_chars > HISTORY_CHAR_BUDGET and len(self.messages) > 3:
            cut = None
            for index in range(2, len(self.messages)):
                if self.messages[index].get("role") == "user":
                    cut = index
                    break
            if cut is None:
                return
            del self.messages[1:cut]
            self.emit("compacted", dropped=cut - 1)

    def status(self) -> dict[str, Any]:
        return {
            "provider": getattr(self.provider, "name", "unknown"),
            "model": self.settings.model if getattr(self.provider, "name", "") != "mock" else "mock",
            "turns": self.turns,
            "messages": len(self.messages),
            "history_chars": self.history_chars,
            "budget": HISTORY_CHAR_BUDGET,
            "usage": dict(self.usage_total),
            "tools": self.registry.names(),
        }


def _clip(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n…（工具输出过长，已截断，原始 {len(text)} 字符）"


def _usage_delta(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    """本轮消耗 = 累计用量之差，用于回答末尾那行小结。"""
    return {key: max(0, after.get(key, 0) - before.get(key, 0)) for key in after}
