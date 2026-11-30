"""工具包入口：注册表 + 默认工具集。

新增工具只需两步：
  1. 写 `build_xxx_tool(settings) -> Tool`；
  2. 在 build_registry 里 register 一行。
Agent 循环不用改，模型通过 schema 自动发现新能力。
"""

from __future__ import annotations

from ..config import Settings
from .base import Tool, ToolError, ToolRegistry, ToolResult
from .web_fetch import build_web_fetch_tool
from .web_search import build_web_search_tool

__all__ = [
    "Tool",
    "ToolError",
    "ToolRegistry",
    "ToolResult",
    "build_registry",
]


def build_registry(settings: Settings | None = None) -> ToolRegistry:
    settings = settings or Settings.from_env()
    registry = ToolRegistry()
    registry.register(build_web_search_tool(settings))
    registry.register(build_web_fetch_tool(settings))
    return registry
