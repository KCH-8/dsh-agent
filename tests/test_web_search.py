"""搜索结果解析器测试：全部离线，用 fixtures 里截取的真实页面结构。"""

from __future__ import annotations

import pytest

from dsh.tools.base import ToolError
from dsh.tools.web_search import (
    SearchResponse,
    SearchResult,
    _looks_blocked,
    parse_bing_html,
    parse_ddg_html,
    parse_so360_html,
    parse_sogou_html,
    search,
)
from tests.conftest import read_fixture


def test_parse_sogou_extracts_title_url_snippet():
    results = parse_sogou_html(read_fixture("sogou.html"))

    assert len(results) >= 2
    first = results[0]
    assert "DeepSeek" in first.title
    assert first.url.startswith("http")
    assert first.engine == "sogou"
    assert len(first.snippet) > 10
    # 二次转义的 &nbsp; 不应该漏进摘要
    assert "&nbsp;" not in first.snippet


def test_parse_so360_keeps_redirect_url():
    results = parse_so360_html(read_fixture("so360.html"))

    assert len(results) >= 2
    assert all(item.url.startswith("http") for item in results)
    assert all(item.engine == "360" for item in results)
    # 360 的真实链接藏在 /link?m= 里，属于正常结果，不能当内部链接丢掉
    assert any("/link" in item.url for item in results)


def test_parse_bing_html():
    results = parse_bing_html(read_fixture("bing.html"))

    assert len(results) >= 2
    assert results[0].url.startswith("http")
    assert results[0].engine == "bing"
    # 标题里不应因为高亮标签出现「DeepSeek| Introducing」这种缺空格
    assert "Introducing" not in results[0].title or " Introducing" in results[0].title


def test_ddg_redirect_is_decoded_and_tracking_removed():
    results = parse_ddg_html(read_fixture("ddg.html"))

    # 广告位与 duckduckgo 站内链接被过滤
    assert len(results) == 3
    assert results[0].url == "https://docs.python.org/3/library/urllib.request.html"
    assert results[1].url == "https://requests.readthedocs.io/en/latest/"

    # utm_* 参数被去掉，业务参数 id 保留
    third = results[2].url
    assert "utm_source" not in third
    assert "id=42" in third
    assert third.startswith("https://example.com/blog/scraping-guide")


def test_dedupe_drops_same_title_and_url():
    html = read_fixture("ddg.html")
    doubled = html.replace("</body>", html.split("<body>")[1].split("</body>")[0] + "</body>")
    results = parse_ddg_html(doubled)
    assert len(results) == 3


def test_looks_blocked_detects_verification_page():
    assert _looks_blocked("<html><title>百度安全验证</title>请输入验证码</html>")
    assert not _looks_blocked("<html><body>正常结果页</body></html>")


def test_empty_query_is_rejected():
    with pytest.raises(ToolError):
        search("   ")


def test_unknown_engine_is_rejected():
    with pytest.raises(ToolError):
        search("python", engine="baidu")


def test_results_carry_source_site():
    """跳转链本身看不出域名，用结果页的 cite 兜底标出来源站点。"""
    results = parse_so360_html(read_fixture("so360.html"))
    assert results[0].site == "www.sina.cn"

    text = SearchResponse(query="deepseek", engine="360", results=results).to_text()
    assert "站点: www.sina.cn" in text


def test_site_not_repeated_when_url_already_has_domain():
    results = parse_bing_html(read_fixture("bing.html"))
    text = SearchResponse(query="deepseek", engine="bing", results=results).to_text()
    # bing 的 URL 里已经有域名，不必再单独打一行「站点」
    assert "站点: www.deepseek.com" not in text


def test_redirect_link_is_flagged():
    results = [
        SearchResult(
            title="示例",
            url="https://www.sogou.com/link?url=hedJjaC291",
            snippet="摘要内容足够长",
            engine="sogou",
        )
    ]
    text = SearchResponse(query="q", engine="sogou", results=results).to_text()
    assert "跳转链" in text
