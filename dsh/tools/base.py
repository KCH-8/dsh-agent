"""工具层基础设施：Tool 描述、ToolRegistry 注册表、统一错误封装。

一个工具 = 名字 + 给模型看的 JSON Schema + 一个 Python 函数。
Agent 只通过 registry 访问工具，从而做到「加工具不改 agent」。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

Handler = Callable[..., tuple[str, dict[str, Any]]]


def tool_timeout_seconds() -> float:
    """单次工具调用的硬上限（秒），0 表示不限制。

    评测环境里 DNS 卡住或站点不响应时，requests 的 timeout 管不到解析阶段，
    一次调用能把整题预算吃光。给每个工具套一个看门狗，超时就当失败返回，
    agent 至少还能拿已有观测作答。
    """
    raw = os.getenv("DSH_TOOL_TIMEOUT", "0").strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _run_watched(func: Callable[[], tuple[str, dict[str, Any]]], seconds: float) -> tuple[str, dict[str, Any]]:
    """在守护线程里跑 func，超过 seconds 就放弃等待。

    用守护线程而不是 ThreadPoolExecutor：后者会在解释器退出时 join，
    恰好会被我们想甩掉的那个卡死请求拖住。
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = func()
        except BaseException as exc:  # noqa: BLE001 原样交给调用方包装
            box["error"] = exc

    worker = threading.Thread(target=target, name="tool-watchdog", daemon=True)
    worker.start()
    worker.join(timeout=seconds)

    if worker.is_alive():
        raise ToolError(f"工具执行超过 {seconds:.0f} 秒，已放弃（时间预算优先）")
    if "error" in box:
        raise box["error"]
    return box["value"]


class ToolError(RuntimeError):
    """工具可预期的失败（参数错、目标站点拒绝、页面不存在等）。"""


@dataclass
class ToolResult:
    """工具执行结果。ok=False 时不抛异常，而是把错误文本喂回模型让它改策略。"""

    content: str
    ok: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def summary_line(self) -> str:
        chars = len(self.content or "")
        return f"{'ok' if self.ok else 'error'} · {chars} 字符"


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    max_retries: int = 0

    def schema(self) -> dict[str, Any]:
        """OpenAI function calling 的工具描述格式。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    # ---------- 执行 ----------

    def run(self, arguments: dict[str, Any] | None) -> ToolResult:
        args = dict(arguments or {})

        # 模型偶尔会把参数包在 __raw__ 里（JSON 解析失败时），直接给出可读错误
        if "__parse_error__" in args:
            return ToolResult(
                content=(
                    f"工具 `{self.name}` 调用失败：{args['__parse_error__']}。"
                    f"请重新用合法 JSON 参数调用。原始参数片段：{args.get('__raw__', '')}"
                ),
                ok=False,
            )

        prepared, error = self._coerce(args)
        if error:
            return ToolResult(content=f"工具 `{self.name}` 参数错误：{error}", ok=False)

        try:
            limit = tool_timeout_seconds()
            if limit > 0:
                content, meta = _run_watched(lambda: self.handler(**prepared), limit)
            else:
                content, meta = self.handler(**prepared)
        except ToolError as exc:
            return ToolResult(content=f"工具 `{self.name}` 执行失败：{exc}", ok=False)
        except TypeError as exc:  # handler 签名与 schema 不一致，属于开发期错误
            return ToolResult(content=f"工具 `{self.name}` 内部参数不匹配：{exc}", ok=False)
        except Exception as exc:  # noqa: BLE001 —— 任何异常都不能炸掉 agent 循环
            return ToolResult(
                content=f"工具 `{self.name}` 执行异常：{exc.__class__.__name__}: {exc}",
                ok=False,
            )

        return ToolResult(content=content, ok=True, meta=meta or {})

    def _coerce(self, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """轻量校验：必填项、丢弃未声明字段、把 "5" 这类字符串转成 int。"""
        properties: dict[str, Any] = self.parameters.get("properties", {})
        required: list[str] = self.parameters.get("required", [])

        missing = [key for key in required if key not in args or args[key] in (None, "")]
        if missing:
            return {}, f"缺少必填参数 {missing}；本工具需要 {required}"

        prepared: dict[str, Any] = {}
        for key, value in args.items():
            if key not in properties:  # 未知字段忽略即可，别让模型因此卡死
                continue
            declared = properties[key].get("type")
            if declared == "integer" and isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value.strip())
            if declared == "number" and isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    pass
            prepared[key] = value
        return prepared, ""


class ToolRegistry:
    """工具集合。run() 永远返回 ToolResult，不向上抛异常。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具重名：{tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def tools(self) -> list[Tool]:
        return list(self._tools.values())

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self._tools.values()]

    def run(self, name: str, arguments: dict[str, Any] | None) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                content=f"没有名为 `{name}` 的工具。本次可用工具：{self.names()}。请从这些工具里重新选择。",
                ok=False,
            )
        return tool.run(arguments)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools
