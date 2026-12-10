"""模型层：把「一次 chat 调用」收敛成一个极窄接口。

Agent 只关心：给我一段 messages，返回 AssistantTurn（文本 + 工具调用）。
换模型 = 换一个 Provider 实现，agent 代码一行不用改。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import requests

from .config import Settings


class LLMError(RuntimeError):
    """模型调用失败（鉴权、限流、协议错误等），携带可读的中文原因。"""


@dataclass
class ToolCall:
    """模型发起的一次工具调用。arguments 已解析为 dict。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""


@dataclass
class AssistantTurn:
    """模型一轮输出。"""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""


class Provider(Protocol):
    """任何能返回 AssistantTurn 的后端都满足这个协议。"""

    name: str

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None) -> AssistantTurn:
        ...


# --------------------------------------------------------------------------- #
# DeepSeek（OpenAI 兼容协议）
# --------------------------------------------------------------------------- #


class DeepSeekProvider:
    """调用 DeepSeek 的 /chat/completions，支持 function calling。"""

    name = "deepseek"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._session = requests.Session()
        self._session.trust_env = settings.trust_env
        if settings.proxy:
            self._session.proxies.update({"http": settings.proxy, "https": settings.proxy})

    # 网络细节都藏在这里，agent 不感知
    def _read_timeout(self) -> float:
        if self.settings.llm_timeout:
            return self.settings.llm_timeout
        return max(30, self.settings.timeout * 4)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None) -> AssistantTurn:
        if not self.settings.has_api_key:
            raise LLMError(
                "没有找到 API Key。请把 .env.example 复制为 .env 并填写 DSH_API_KEY，"
                "或者用 `python -m dsh --mock` 跑离线演示。"
            )

        payload: dict[str, Any] = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
        }

        last_error = ""
        for attempt in range(3):
            try:
                resp = self._session.post(
                    self.settings.chat_url,
                    json=payload,
                    headers=headers,
                    timeout=(min(10, self.settings.llm_timeout or 10), self._read_timeout()),
                )
            except requests.RequestException as exc:
                last_error = f"网络异常：{exc.__class__.__name__} {exc}"
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMError(f"请求模型失败，{last_error}") from exc

            if resp.status_code == 401:
                raise LLMError("鉴权失败（401）：API Key 无效或已过期，请检查 .env 里的 DSH_API_KEY。")
            if resp.status_code == 402:
                raise LLMError("余额不足（402）：请到 DeepSeek 控制台充值后再试。")
            if resp.status_code == 429:
                last_error = "触发限流（429）"
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise LLMError(f"{last_error}，请稍后再试。")
            if resp.status_code >= 500:
                last_error = f"服务端错误（{resp.status_code}）"
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMError(f"{last_error}，稍后重试或换模型。")
            if resp.status_code != 200:
                raise LLMError(f"模型返回 HTTP {resp.status_code}：{resp.text[:300]}")

            try:
                data = resp.json()
            except ValueError as exc:
                raise LLMError(f"模型返回的不是合法 JSON：{resp.text[:200]}") from exc

            choices = data.get("choices") or []
            if not choices:
                raise LLMError(f"模型返回空 choices：{json.dumps(data, ensure_ascii=False)[:300]}")

            return _parse_choice(choices[0], data.get("usage") or {})

        raise LLMError(last_error or "模型调用失败")


def _parse_choice(choice: dict[str, Any], usage: dict[str, Any]) -> AssistantTurn:
    message = choice.get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):  # 少数网关会返回分段内容
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))

    calls: list[ToolCall] = []
    for index, raw_call in enumerate(message.get("tool_calls") or []):
        function = raw_call.get("function") or {}
        raw_args = function.get("arguments") or "{}"
        args, parse_error = _loads_arguments(raw_args)
        if parse_error:
            # 参数不是合法 JSON 时仍然交给上层：让模型看到错误并自我修正，
            # 比在客户端静默丢弃更有教学价值。
            args = {"__parse_error__": parse_error, "__raw__": raw_args[:500]}
        calls.append(
            ToolCall(
                id=raw_call.get("id") or f"call_{index}",
                name=function.get("name") or "",
                arguments=args,
                raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False),
            )
        )

    return AssistantTurn(
        content=content.strip(),
        tool_calls=calls,
        reasoning=(message.get("reasoning_content") or "").strip(),
        usage=usage,
        finish_reason=choice.get("finish_reason") or "",
    )


def _loads_arguments(raw: Any) -> tuple[dict[str, Any], str]:
    if isinstance(raw, dict):
        return raw, ""
    text = (raw or "").strip() or "{}"
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"arguments 不是合法 JSON（{exc.msg}）"
    if not isinstance(value, dict):
        return {}, "arguments 必须是 JSON 对象"
    return value, ""


# --------------------------------------------------------------------------- #
# Mock（离线演示 / 单元测试用）
# --------------------------------------------------------------------------- #


MAX_MOCK_FETCH = 3  # mock 模式下最多换 3 条结果尝试抓正文


class MockProvider:
    """不联网的假模型：用固定策略驱动工具调用，用来证明 agent 闭环是通的。

    策略：
      1. 用户话里出现 http(s) 链接 → 直接 web_fetch；
      2. 否则 → web_search；
      3. 拿到搜索结果后 → 挑第一条链接 web_fetch（演示两步链路）；
      4. 有了网页正文 → 生成一段总结并收尾。
    """

    name = "mock"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings(mock=True)
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"mock_call_{self._seq}"

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None) -> AssistantTurn:
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        last_user = _last_content(messages, "user")

        # 强制收尾（agent 达到步数上限时会不带 tools 再问一次）
        if tools is None:
            return AssistantTurn(content=self._summarize(tool_messages))

        if not tool_messages:
            url = _first_url(last_user)
            if url:
                return AssistantTurn(
                    tool_calls=[ToolCall(self._next_id(), "web_fetch", {"url": url, "max_chars": 4000})]
                )
            return AssistantTurn(
                tool_calls=[ToolCall(self._next_id(), "web_search", {"query": last_user.strip()[:120], "max_results": 5})]
            )

        # 搜索结果 → 逐条抓详情页；上一条抓取失败（站点反爬 5xx / 超时）就换下一条，
        # 最多试 MAX_MOCK_FETCH 条 —— 真实模型看到工具报错也会这么换策略
        search_content = ""
        for message in reversed(tool_messages):
            if _tool_name(message) == "web_search":
                search_content = message.get("content") or ""
                break

        urls = _result_urls(search_content)
        fetches = [m for m in tool_messages if _tool_name(m) == "web_fetch"]
        last_failed = bool(fetches) and "执行失败" in (fetches[-1].get("content") or "")
        if (not fetches or last_failed) and len(fetches) < min(MAX_MOCK_FETCH, len(urls)):
            return AssistantTurn(
                tool_calls=[
                    ToolCall(
                        self._next_id(),
                        "web_fetch",
                        {"url": urls[len(fetches)], "max_chars": 4000},
                    )
                ]
            )

        return AssistantTurn(content=self._summarize(tool_messages))

    @staticmethod
    def _summarize(tool_messages: list[dict[str, Any]]) -> str:
        if not tool_messages:
            return "（mock 模式）你好，我是 dsh 的离线演示后端，没有调用任何工具。"
        blocks = []
        for msg in tool_messages[-2:]:
            name = _tool_name(msg)
            body = (msg.get("content") or "").strip()
            preview = body[:600] + ("…" if len(body) > 600 else "")
            blocks.append(f"### 工具 {name} 的返回（截断展示）\n\n```text\n{preview}\n```")
        return (
            "（mock 模式 · 未调用真实模型）工具链路已跑通，下面是最近两次观测的原文：\n\n"
            + "\n\n".join(blocks)
            + "\n\n配置 `DSH_API_KEY` 后，这一段会换成模型基于这些观测写的正式回答。"
        )


# --------------------------------------------------------------------------- #
# 小工具函数
# --------------------------------------------------------------------------- #


def _last_content(messages: list[dict[str, Any]], role: str) -> str:
    for msg in reversed(messages):
        if msg.get("role") == role:
            content = msg.get("content")
            return content if isinstance(content, str) else ""
    return ""


def _tool_name(message: dict[str, Any]) -> str:
    return str(message.get("name") or "")


_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]，。]+")


def _first_url(text: str) -> str:
    match = _URL_RE.search(text or "")
    return match.group(0) if match else ""


def _result_urls(search_output: str) -> list[str]:
    """按顺序取出搜索结果里的全部 URL（去重由 web_search 负责）。"""
    return re.findall(r"^URL:\s*(\S+)", search_output or "", flags=re.MULTILINE)


def build_provider(settings: Settings) -> Provider:
    """按配置选后端：mock 优先，其次真实 DeepSeek。"""
    if settings.mock:
        return MockProvider(settings)
    return DeepSeekProvider(settings)
