"""正文抽取与抓取安全检查测试（不联网）。"""

from __future__ import annotations

import pytest

from dsh.tools.base import ToolError
from dsh.tools.web_fetch import (
    _assert_public_url,
    _normalize_url,
    _truncate,
    html_to_text,
)
from tests.conftest import read_fixture


def test_html_to_text_keeps_structure_and_drops_noise():
    title, text = html_to_text(read_fixture("article.html"), "https://example.com/post/1")

    # 标题
    assert "requests + BeautifulSoup" in title
    assert "# 用 requests + BeautifulSoup 写一个会重试的爬虫" in text
    assert "## 一、整体流程" in text

    # 列表与表格结构被保留
    assert "- 构造 Session，设置 User-Agent 与超时" in text
    assert "中文乱码 | 响应头没声明 charset" in text

    # 代码块保留
    assert "```" in text and "resp.raise_for_status()" in text

    # 噪音被清理
    for noise in ("这行脚本不应出现在正文里", "导航首页", "评论区第一条", "广告位招租", "热门文章推荐", "备案号"):
        assert noise not in text


def test_html_to_text_resolves_relative_links():
    _, text = html_to_text(read_fixture("article.html"), "https://example.com/post/1")
    assert "[重试策略说明](https://example.com/docs/retry)" in text


def test_html_to_text_on_page_without_content():
    title, text = html_to_text("<html><body><script>var a=1</script></body></html>")
    assert text == ""


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8000/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
    ],
)
def test_private_addresses_are_rejected(url):
    with pytest.raises(ToolError):
        _assert_public_url(url)


def test_non_http_scheme_is_rejected():
    with pytest.raises(ToolError):
        _assert_public_url("file:///etc/passwd")


def test_normalize_url_adds_scheme():
    assert _normalize_url("example.com/a") == "https://example.com/a"
    with pytest.raises(ToolError):
        _normalize_url("   ")


def test_truncate_prefers_paragraph_boundary():
    text = "第一段" * 100 + "\n\n" + "第二段" * 100
    cut, truncated = _truncate(text, 400)
    assert truncated is True
    assert cut.startswith("第一段")
    assert cut.endswith("（正文已截断，以下内容未抓取）")


def test_truncate_keeps_short_text_intact():
    cut, truncated = _truncate("短文本", 100)
    assert cut == "短文本"
    assert truncated is False
