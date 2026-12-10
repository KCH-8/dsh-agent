"""Harness Bench 接入层测试（不联网、不调模型）。

重点校验平台会逐行检查的东西：字段名、取值类型、seq 连续性、turn 起点。
这些错了不会「扣分」，而是整题 output_error，所以值得单独盯。
"""

from __future__ import annotations

import json

import pytest

from dsh.harness import (
    _clean_answer,
    build_trace,
    discover_model,
    is_harness_invocation,
    parse_args,
)


def test_is_harness_invocation_detects_platform_args():
    assert is_harness_invocation(["--baseurl", "http://x", "--key", "k", "prompt", "q"])
    assert is_harness_invocation(["--key", "k", "prompt", "q"])
    assert not is_harness_invocation(["--mock", "你好"])


def test_parse_args_reads_three_segments():
    baseurl, key, prompt = parse_args(
        ["--baseurl", "https://h/model/v1", "--key", "sk-temp", "prompt", "19 与 23 的和？"]
    )
    assert baseurl == "https://h/model/v1"
    assert key == "sk-temp"
    assert prompt == "19 与 23 的和？"


def test_parse_args_keeps_prompt_spaces_and_newlines():
    prompt = "第一行\n第二行 有 空格\n![附件 1](https://e/x.png)"
    _, _, parsed = parse_args(["--baseurl", "u", "--key", "k", "prompt", prompt])
    assert parsed == prompt


def test_parse_args_rejects_missing_prompt():
    with pytest.raises(ValueError):
        parse_args(["--baseurl", "u", "--key", "k"])


def test_parse_args_rejects_missing_key():
    with pytest.raises(ValueError):
        parse_args(["--baseurl", "u", "prompt", "q"])


MESSAGES = [
    {"role": "system", "content": "系统提示"},
    {"role": "user", "content": "问题"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "x"}'},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "name": "web_search", "content": "3 条结果"},
    {"role": "assistant", "content": "答案"},
]


def test_trace_seq_is_consecutive_from_zero():
    records = build_trace(MESSAGES, 1_700_000_000_000)
    assert [r["seq"] for r in records] == list(range(len(records)))


def test_trace_turn_starts_at_one_and_system_is_zero():
    records = build_trace(MESSAGES, 1_700_000_000_000)
    assert records[0]["role"] == "system" and records[0]["turn"] == 0
    assert records[1]["role"] == "user" and records[1]["turn"] == 1
    assert all(r["turn"] == 1 for r in records[2:])


def test_tool_record_has_exact_fields_only():
    tool = next(r for r in build_trace(MESSAGES, 0) if r["role"] == "tool")
    # 多一个 content 字段平台就会判 output_error
    assert set(tool) == {"seq", "turn", "time", "role", "name", "arguments", "result"}
    assert isinstance(tool["arguments"], dict)
    assert isinstance(tool["result"], str)


def test_tool_arguments_string_is_parsed_into_object():
    tool = next(r for r in build_trace(MESSAGES, 0) if r["role"] == "tool")
    assert tool["arguments"] == {"query": "x"}


def test_step_limit_notice_is_context_not_user():
    messages = MESSAGES[:2] + [
        {"role": "user", "content": "（系统提示：本轮已用完 4 次工具调用额度。请直接回答。）"},
        {"role": "assistant", "content": "答案"},
    ]
    records = build_trace(messages, 0)
    context = next(r for r in records if r["role"] == "context")
    assert context["turn"] == 1
    assert context["source"] == "step_limit"
    assert max(r["turn"] for r in records) == 1


def test_broken_tool_arguments_fall_back_to_raw():
    messages = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c", "function": {"name": "web_fetch", "arguments": "{not json"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c", "name": "web_fetch", "content": "x"},
    ]
    tool = next(r for r in build_trace(messages, 0) if r["role"] == "tool")
    assert isinstance(tool["arguments"], dict)


def test_clean_answer_strips_wrapping_quotes_and_secret():
    assert _clean_answer("  \"42\"  ", "sk-secret") == "42"
    assert _clean_answer("sk-secret42", "sk-secret") == "42"
    assert _clean_answer("", "k") == "无法确定"


def test_clean_answer_joins_multiline_into_one_line():
    assert _clean_answer("2023年9月24日\n8:52 MDT\nUtah Test and Training Range", "k") == (
        "2023年9月24日，8:52 MDT，Utah Test and Training Range"
    )


def test_clean_answer_strips_markdown_emphasis():
    assert _clean_answer("**R** 与 `q`", "k") == "R 与 q"


def test_clean_answer_strips_answer_prefix():
    # 精确匹配评分下，「答案：42」和「42」是两个答案
    assert _clean_answer("答案：42", "") == "42"
    assert _clean_answer("最终答案: Apache-2.0", "") == "Apache-2.0"


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, payload=None, raises=False, status=200):
        self.payload = payload
        self.raises = raises
        self.status = status

    def get(self, *args, **kwargs):
        if self.raises:
            import requests

            raise requests.RequestException("boom")
        return _FakeResponse(self.payload, self.status)


def _settings(**kwargs):
    from dataclasses import replace

    from dsh.config import Settings

    return replace(Settings(), **kwargs)


def test_discover_model_prefers_models_endpoint():
    session = _FakeSession({"data": [{"id": "platform-model-a"}, {"id": "b"}]})
    assert discover_model(_settings(base_url="https://h/v1"), session) == "platform-model-a"


def test_discover_model_falls_back_when_endpoint_unreachable():
    session = _FakeSession(raises=True)
    assert discover_model(_settings(base_url="https://h/v1", model="deepseek-chat"), session) == "deepseek-chat"


def test_discover_model_falls_back_on_unauthorized():
    session = _FakeSession({"error": "nope"}, status=401)
    assert discover_model(_settings(base_url="https://h/v1", model="fallback"), session) == "fallback"


def test_trace_json_roundtrip_is_one_object_per_line():
    lines = "\n".join(json.dumps(r, ensure_ascii=False) for r in build_trace(MESSAGES, 0)).splitlines()
    assert len(lines) == len(build_trace(MESSAGES, 0))
    assert all(json.loads(line) for line in lines)


# --------------------------------------------------------------------------- #
# 多模态附件
# --------------------------------------------------------------------------- #


def test_plain_prompt_stays_string():
    from dsh.harness import build_user_content

    assert build_user_content("求 19 与 23 的和") == "求 19 与 23 的和"


def test_image_markdown_becomes_image_part():
    from dsh.harness import build_user_content

    prompt = "按索引图找决议。\n![附件 1](https://bench.example/assets/a.png?ticket=x)"
    parts = build_user_content(prompt, with_images=True)
    assert isinstance(parts, list)
    assert parts[0]["type"] == "text"
    assert "图片已附" in parts[0]["text"]
    assert parts[1] == {"type": "image_url", "image_url": {"url": "https://bench.example/assets/a.png?ticket=x"}}


def test_images_are_capped():
    from dsh.harness import build_user_content

    prompt = "\n".join(f"![附件 {i}](https://e/{i}.png)" for i in range(7))
    parts = build_user_content(prompt, with_images=True)
    assert len([p for p in parts if p["type"] == "image_url"]) == 4


def test_content_text_flattens_parts():
    from dsh.harness import content_text

    parts = [{"type": "text", "text": "题目"}, {"type": "image_url", "image_url": {"url": "u"}}]
    assert content_text(parts) == "题目"
    assert content_text("纯文本") == "纯文本"


def test_image_fallback_retries_without_images():
    from dsh.harness import ImageFallbackProvider
    from dsh.llm import AssistantTurn, LLMError

    seen = []

    class _Provider:
        name = "fake"

        def chat(self, messages, tools=None):
            seen.append(messages[0]["content"])
            if isinstance(messages[0]["content"], list):
                raise LLMError("model does not support image_url")
            return AssistantTurn(content="42")

    provider = ImageFallbackProvider(_Provider())
    messages = [{"role": "user", "content": [{"type": "text", "text": "题目"}, {"type": "image_url", "image_url": {"url": "u"}}]}]
    turn = provider.chat(messages)
    assert turn.content == "42"
    assert isinstance(seen[0], list) and seen[1] == "题目"


def test_clean_answer_drops_urls_and_dangling_source_paren():
    raw = "2024年，1714，《周礼·考工记》（来源：https://whc.unesco.org/en/list/1714/）"
    assert _clean_answer(raw, "k") == "2024年，1714，《周礼·考工记》"
    assert _clean_answer("答案见 https://example.com/x", "k") == "答案见"


def test_tool_markup_is_treated_as_invalid_answer():
    from dsh.harness import _looks_like_tool_markup

    assert _looks_like_tool_markup('<｜tool_calls>，<｜invoke name="web_fetch">')
    assert _looks_like_tool_markup('invoke name="web_fetch" parameter name="url"')
    # 正常答案里出现英文单词不算
    assert not _looks_like_tool_markup("2023年9月24日，8:52 MDT，Utah Test and Training Range")
    # 程序自己的兜底话术也不能当成答案交上去
    assert _looks_like_tool_markup("已达到 4 步工具调用上限，且模型没有给出收尾回答")


def test_clean_answer_drops_trailing_source_label():
    assert _clean_answer("2024年，1714，《周礼·考工记》，来源链接：", "k") == "2024年，1714，《周礼·考工记》"
    assert _clean_answer("2023年9月24日，8:52 MDT，Utah Test and Training Range，参考", "k") == (
        "2023年9月24日，8:52 MDT，Utah Test and Training Range"
    )
