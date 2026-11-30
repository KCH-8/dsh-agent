"""模型层测试：tool_calls 解析、异常参数、配置拼接。"""

from __future__ import annotations

import pytest

from dsh.config import Settings
from dsh.llm import _parse_choice


def test_parse_choice_reads_tool_calls():
    turn = _parse_choice(
        {
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "web_search", "arguments": '{"query": "爬虫", "max_results": 3}'},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        },
        {"total_tokens": 12},
    )

    assert turn.finish_reason == "tool_calls"
    assert turn.usage == {"total_tokens": 12}
    assert len(turn.tool_calls) == 1
    call = turn.tool_calls[0]
    assert (call.id, call.name) == ("call_abc", "web_search")
    assert call.arguments == {"query": "爬虫", "max_results": 3}


def test_invalid_json_arguments_are_surfaced_to_the_model():
    turn = _parse_choice(
        {
            "message": {
                "tool_calls": [
                    {"id": "c1", "function": {"name": "web_fetch", "arguments": "{url: bad"}},
                ]
            }
        },
        {},
    )
    args = turn.tool_calls[0].arguments
    assert "__parse_error__" in args
    assert "不是合法 JSON" in args["__parse_error__"]


def test_reasoning_content_is_kept_separate():
    turn = _parse_choice(
        {"message": {"content": "答案", "reasoning_content": "思考过程"}},
        {},
    )
    assert turn.content == "答案"
    assert turn.reasoning == "思考过程"


def test_content_as_list_is_joined():
    turn = _parse_choice(
        {"message": {"content": [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]}},
        {},
    )
    assert turn.content == "第一段第二段"


@pytest.mark.parametrize(
    "base_url,expected",
    [
        ("https://api.deepseek.com/v1", "https://api.deepseek.com/v1/chat/completions"),
        ("https://api.deepseek.com/v1/", "https://api.deepseek.com/v1/chat/completions"),
        ("https://gw.example.com/v1/chat/completions", "https://gw.example.com/v1/chat/completions"),
    ],
)
def test_chat_url_joining(base_url, expected):
    assert Settings(base_url=base_url).chat_url == expected


def test_api_key_masking():
    assert Settings().masked_key == "(未配置)"
    assert Settings(api_key="sk-1234567890abcdef").masked_key == "sk-123...cdef"
