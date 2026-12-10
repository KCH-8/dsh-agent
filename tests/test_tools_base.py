"""工具注册表测试：schema 形状、参数校验、错误不外抛。"""

from __future__ import annotations

import pytest

from dsh.tools import Tool, ToolRegistry


def _echo(text: str = "hi", times: int = 1) -> tuple[str, dict]:
    return f"echo:{text}*{times}", {"times": times}


def _make_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="echo",
            description="回显",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}, "times": {"type": "integer"}},
                "required": ["text"],
            },
            handler=_echo,
        )
    )
    return registry


def test_schema_matches_openai_function_calling_shape():
    schema = _make_registry().schemas()[0]
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "echo"
    assert schema["function"]["parameters"]["required"] == ["text"]


def test_missing_required_argument_returns_readable_error():
    result = _make_registry().run("echo", {})
    assert result.ok is False
    assert "缺少必填参数" in result.content


def test_unknown_tool_lists_available_tools():
    result = _make_registry().run("nope", {})
    assert result.ok is False
    assert "echo" in result.content


def test_string_integer_is_coerced():
    result = _make_registry().run("echo", {"text": "a", "times": "3"})
    assert result.ok is True
    assert result.content == "echo:a*3"


def test_unknown_arguments_are_dropped():
    result = _make_registry().run("echo", {"text": "a", "nonsense": 1})
    assert result.ok is True


def test_handler_exception_is_captured():
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="boom",
            description="炸",
            parameters={"type": "object", "properties": {}, "required": []},
            handler=lambda: (_ for _ in ()).throw(RuntimeError("内部错误")),
        )
    )
    result = registry.run("boom", {})
    assert result.ok is False
    assert "执行异常" in result.content and "内部错误" in result.content


def test_duplicate_tool_name_is_rejected():
    registry = _make_registry()
    with pytest.raises(ValueError):
        registry.register(
            Tool(name="echo", description="重复", parameters={"type": "object", "properties": {}}, handler=_echo)
        )


def test_tool_watchdog_returns_error_instead_of_hanging(monkeypatch):
    """DNS 卡死这类 requests timeout 管不到的情况，必须由看门狗兜住。"""
    import time as _time

    from dsh.tools.base import Tool, ToolRegistry

    def slow(query: str):
        _time.sleep(2)
        return "太慢了", {}

    tool = Tool(
        name="slow",
        description="d",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        handler=slow,
    )
    registry = ToolRegistry()
    registry.register(tool)

    monkeypatch.setenv("DSH_TOOL_TIMEOUT", "0.3")
    started = _time.monotonic()
    result = registry.run("slow", {"query": "x"})
    assert result.ok is False
    assert "超过" in result.content
    assert _time.monotonic() - started < 1.5
