"""正文抽取与抓取安全检查测试（不联网）。"""

from __future__ import annotations

import pytest

import dsh.tools.web_fetch as web_fetch
from dsh.tools.base import ToolError
from dsh.tools.web_fetch import (
    _assert_public_url,
    _normalize_url,
    _redirect_target,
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


# --------------------------------------------------------------------------- #
# 跳转壳页（搜索引擎结果链接）
# --------------------------------------------------------------------------- #


def test_redirect_target_reads_sogou_shell():
    """搜狗 link?url= 壳页只有一行 location.replace，必须能取出真实地址。"""
    target = _redirect_target(read_fixture("redirect_shell.html"), "https://www.sogou.com/link?url=abc")
    assert target == "https://example.com/post/1"


def test_redirect_target_reads_meta_refresh_with_content_first():
    html = """<html><head><meta content="0; url=https://example.com/a" http-equiv="refresh"></head></html>"""
    assert _redirect_target(html, "https://example.com/") == "https://example.com/a"


def test_redirect_target_ignores_real_page():
    """正常页面里也可能出现 location.href，但不能当成壳页。"""
    html = read_fixture("article.html")
    assert _redirect_target(html, "https://example.com/post/1") is None


def test_redirect_target_ignores_small_page_with_text():
    """页面虽小，但有成段正文，就不能当成跳转壳页（否则会跟丢正文）。"""
    html = (
        "<p>这是正文第一段，讲的是 requests 的重试策略与超时设置，内容足够长。"
        "第二段继续解释指数退避怎么写，为什么要加随机抖动，以及如何处理 429。"
        "第三段说清楚 Session 复用连接池带来的收益，并给出实测数据。</p>"
        '<script>document.location.href = "/next"</script>'
    )
    assert _redirect_target(html, "https://example.com/") is None


class _FakeResponse:
    def __init__(self, url: str, body: str, content_type: str = "text/html; charset=utf-8") -> None:
        self.url = url
        self.status_code = 200
        self.headers = {"Content-Type": content_type}
        self._body = body.encode("utf-8")

    def iter_content(self, chunk_size: int = 65536):
        yield self._body

    def close(self) -> None:
        pass


def test_fetch_follows_redirect_shell(monkeypatch):
    """端到端：壳页 → 真实文章，两跳都经过安全校验，最终正文来自目标页。"""
    calls: list[str] = []

    def fake_get(session, url, **kwargs):
        calls.append(url)
        if "sogou.com" in url:
            return _FakeResponse(url, read_fixture("redirect_shell.html"))
        return _FakeResponse(url, read_fixture("article.html"))

    checked: list[str] = []
    monkeypatch.setattr(web_fetch, "http_get", fake_get)
    monkeypatch.setattr(web_fetch, "build_session", lambda settings: object())
    monkeypatch.setattr(web_fetch, "_assert_public_url", lambda url: checked.append(url))
    monkeypatch.setattr(web_fetch, "_robots_allows", lambda url, settings: True)

    result = web_fetch.fetch("https://www.sogou.com/link?url=abc", max_chars=4000)

    assert calls == ["https://www.sogou.com/link?url=abc", "https://example.com/post/1"]
    assert result.final_url == "https://example.com/post/1"
    assert result.url == "https://www.sogou.com/link?url=abc"
    assert "重试" in result.text
    # SSRF 检查对每一跳都执行，防止被壳页带到内网
    assert checked == ["https://www.sogou.com/link?url=abc", "https://example.com/post/1"]


def test_fetch_stops_after_max_hops(monkeypatch):
    """壳页指向壳页的环，必须有限次后放弃，不能死循环。"""
    def fake_get(session, url, **kwargs):
        return _FakeResponse(url, read_fixture("redirect_shell.html"))

    monkeypatch.setattr(web_fetch, "http_get", fake_get)
    monkeypatch.setattr(web_fetch, "build_session", lambda settings: object())
    monkeypatch.setattr(web_fetch, "_assert_public_url", lambda url: None)
    monkeypatch.setattr(web_fetch, "_robots_allows", lambda url, settings: True)

    with pytest.raises(ToolError):
        web_fetch.fetch("https://www.sogou.com/link?url=loop", max_chars=1000)
