"""web_search：不依赖任何搜索 API，直接抓 HTML 结果页再解析。

通道（按 auto 顺序降级）：
  0. 头条搜索（so.toutiao.com）—— 服务端直出 HTML，国内机房可直连，摘要质量最好；
  1. 搜狗（www.sogou.com/web）—— 中文长查询相关度好，但机房 IP 常触发人机验证；
  2. 360 搜索（www.so.com/s）—— 结构规整，同样可能被验证码拦截；
  3. Bing（www.bing.com/search）—— 英文覆盖好；无 Cookie 时常只回站点首页这类泛结果；
  4. DuckDuckGo HTML / Lite —— 干净稳定，但国内多数网络连不通（务必短超时、少重试）。

为什么不用官方 API：本项目的目标是练「发请求 → 处理编码 → 解析 DOM → 清洗链接」
这套爬虫基本功，同时保证老师拿到代码、不配任何 key 也能复现。

实测结论（写进 README 也是加分项）：
  - 百度（www.baidu.com/s）连续请求两次就返回「百度安全验证」，本题不采用；
  - 搜狗 / 360 在住宅网络可用，在评测机房的 IP 上会稳定返回验证码；
  - DuckDuckGo 在无代理环境下直接超时，重试 3 次能白烧 50 秒，必须短超时；
  - 头条搜索的 HTML 里结果与摘要是服务端渲染的，解析稳定，故作为首选。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from ..config import Settings
from .base import Tool, ToolError
from .net import build_session, decode_bytes, http_get

TOUTIAO_ENDPOINT = "https://so.toutiao.com/search"
SOGOU_ENDPOINT = "https://www.sogou.com/web"
SO360_ENDPOINT = "https://www.so.com/s"
BING_ENDPOINT = "https://www.bing.com/search"
DDG_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"
DDG_LITE_ENDPOINT = "https://lite.duckduckgo.com/lite/"

SNIPPET_LIMIT = 320
TITLE_LIMIT = 180

# 单次 search 调用的总时间上限（秒）：超过就带着已有通道的结果返回，
# 不再逐个降级。评测单题只有 180 秒，一次搜索吃掉一半就没法玩了。
SEARCH_BUDGET_SECONDS = float(os.getenv("DSH_SEARCH_BUDGET", "14"))

# 结果里的内部跳转/广告域名（/link 前缀的跳转除外，那是正常结果）
_BLOCKED_HOSTS = (
    "duckduckgo.com",
    "bing.com",
    "microsofttranslator.com",
    "sogou.com",
    "so.com",
    "baidu.com",
)

# 触发反爬校验时的页面特征
_BLOCK_MARKERS = ("安全验证", "验证码", "unusual traffic", "captcha", "robot check")


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str = ""
    engine: str = ""
    site: str = ""  # 来源站点；搜狗/360 的跳转链自身看不出域名，靠结果页的 cite 兜底


@dataclass
class SearchResponse:
    query: str
    engine: str = ""
    results: list[SearchResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_text(self) -> str:
        """转成给模型看的紧凑文本：标题 + URL + 摘要，编号便于引用。"""
        if not self.results:
            lines = [f"搜索「{self.query}」没有拿到结果。"]
            if self.notes:
                lines.append("过程记录：")
                lines.extend(f"- {note}" for note in self.notes)
            lines.append("建议：换更具体的关键词；或如果你已经知道网址，直接用 web_fetch 抓取。")
            return "\n".join(lines)

        lines = [
            f"搜索：{self.query}",
            f"引擎：{self.engine}　结果数：{len(self.results)}",
            "-" * 60,
        ]
        for index, item in enumerate(self.results, start=1):
            lines.append(f"[{index}] {_truncate(item.title, TITLE_LIMIT)}")
            lines.append(f"URL: {item.url}")
            if item.site and item.site not in item.url:
                lines.append(f"站点: {item.site}")
            if _is_redirect_link(item.url):
                lines.append("说明: 这是搜索站的跳转链，web_fetch 会自动跟随到真实页面")
            if item.snippet:
                lines.append(f"摘要: {_truncate(item.snippet, SNIPPET_LIMIT)}")
            lines.append("")
        if self.notes:
            lines.append("（降级记录：" + "；".join(self.notes) + "）")
        lines.append("提示：需要正文细节时，对上面的 URL 调用 web_fetch。")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 解析器：纯函数，输入 HTML 输出结构化结果（便于离线单测）
# --------------------------------------------------------------------------- #


def parse_sogou_html(html: str) -> list[SearchResult]:
    """搜狗：结果块是 div.vrwrap，标题在 h3，摘要在若干类名里迭代出现。"""
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    for block in soup.select("div.vrwrap"):
        heading = block.select_one("h3")
        link = heading.select_one("a") if heading is not None else None
        if link is None:
            continue
        title = _node_text(heading)
        url = _normalize_href(link.get("href"), "https://www.sogou.com")
        if not title or not url:
            continue
        snippet = ""
        for selector in ("div.str_info", "div.fz-mid", "div.space-txt", "div.text-layout", "[class*='summary']"):
            node = block.select_one(selector)
            if node is not None:
                snippet = _node_text(node)
                if len(snippet) >= 10:
                    break
        if len(snippet) < 10:
            snippet = _longest_leaf_text(block, exclude=title)
        results.append(
            SearchResult(
                title=title,
                url=url,
                snippet=snippet,
                engine="sogou",
                site=_extract_site(block.select_one("a.citeLinkClass") or block.select_one("cite")),
            )
        )
    return _dedupe(results)


def parse_so360_html(html: str) -> list[SearchResult]:
    """360 搜索：结果块是 li.res-list，标题在 h3，摘要在 p.res-desc。"""
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    for block in soup.select("li.res-list"):
        heading = block.select_one("h3")
        link = heading.select_one("a") if heading is not None else None
        if link is None:
            continue
        title = _node_text(heading)
        url = _normalize_href(link.get("href"), "https://www.so.com")
        if not title or not url:
            continue
        snippet = _first_text(block, ("p.res-desc", "div.res-desc", "div.res-rich", "p"))
        if len(snippet) < 10:
            snippet = _longest_leaf_text(block, exclude=title)
        results.append(
            SearchResult(
                title=title,
                url=url,
                snippet=snippet,
                engine="360",
                site=_extract_site(block.select_one("cite") or block.select_one(".res-linkinfo")),
            )
        )
    return _dedupe(results)


def parse_toutiao_html(html: str) -> list[SearchResult]:
    """头条搜索：每张结果卡是一个 href 含 /search/jump 的链接，卡片文字 = 标题 + 摘要。

    标题本身也在卡片里，用换行/句读切成「标题 / 摘要」。链接里的 url 参数
    （或 zlink 页的 h5_url）就是真实目标地址，web_fetch 能顺着抓。
    """
    soup = BeautifulSoup(html, "html.parser")
    merged: dict[str, SearchResult] = {}

    for link in soup.select('a[href*="/search/jump"]'):
        text = _node_text(link)
        if len(text) < 8:
            continue
        url = _toutiao_target(link.get("href") or "")
        if not url:
            continue
        key = url.split("?")[0]
        title, snippet = _split_title(text)

        # 同一篇文章常出现「标题卡 + 摘要卡」两次：标题取先出现的，
        # 摘要取更长的那条，避免把整段摘要当成标题。
        current = merged.get(key)
        if current is None:
            merged[key] = SearchResult(title=title, url=url, snippet=snippet, engine="toutiao")
            continue
        if len(snippet) > len(current.snippet):
            current.snippet = snippet

    results = [item for item in merged.values() if item.title]
    return _dedupe(results)[:12]


def _toutiao_target(href: str) -> str:
    """头条结果链接里带 url=真实地址；zlink 页则再取一次 h5_url。"""
    href = unescape(href)
    if href.startswith("/"):
        href = urljoin("https://so.toutiao.com", href)
    query = parse_qs(urlparse(href).query)
    target = unquote((query.get("url") or [""])[0])
    if "h5_url=" in target:
        inner = parse_qs(urlparse(target).query).get("h5_url") or [""]
        target = inner[0]
    return target if target.startswith("http") else ""


def _split_title(text: str) -> tuple[str, str]:
    """卡片文字拆成标题与摘要：第一个句号/问号/感叹号前是标题。"""
    text = " ".join(text.split())
    match = re.search(r"[。！？?!]", text)
    if match and 12 <= match.start() <= TITLE_LIMIT:
        return text[: match.start()].strip(), text[match.start() + 1 :].strip()
    if len(text) > TITLE_LIMIT:
        return text[:TITLE_LIMIT], text[TITLE_LIMIT:]
    return text, ""


def parse_bing_html(html: str) -> list[SearchResult]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    for block in soup.select("li.b_algo"):
        link = block.select_one("h2 a")
        if link is None:
            continue
        title = _node_text(link)
        url = (link.get("href") or "").strip()
        if not title or not url.startswith("http"):
            continue
        snippet = _first_text(block, (".b_caption p", "p"))
        results.append(
            SearchResult(
                title=title,
                url=_strip_tracking(url),
                snippet=snippet,
                engine="bing",
                site=_extract_site(block.select_one("cite")),
            )
        )
    return _dedupe(results)


def parse_ddg_html(html: str) -> list[SearchResult]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    for block in soup.select("div.result"):
        link = block.select_one("a.result__a")
        if link is None:
            continue
        title = _node_text(link)
        url = _decode_ddg_href(link.get("href") or "")
        if not title or not url:
            continue
        snippet = _first_text(block, (".result__snippet",))
        results.append(SearchResult(title=title, url=url, snippet=snippet, engine="duckduckgo"))
    return _dedupe(results)


def parse_ddg_lite(html: str) -> list[SearchResult]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    for link in soup.select("a.result-link"):
        title = _node_text(link)
        url = _decode_ddg_href(link.get("href") or "")
        if not title or not url:
            continue
        snippet = ""
        row = link.find_parent("tr")
        if row is not None:
            next_row = row.find_next_sibling("tr")
            if next_row is not None:
                cell = next_row.select_one("td.result-snippet")
                if cell is not None:
                    snippet = _node_text(cell)
        results.append(SearchResult(title=title, url=url, snippet=snippet, engine="duckduckgo-lite"))
    return _dedupe(results)


# --------------------------------------------------------------------------- #
# 文本 / 链接清洗
# --------------------------------------------------------------------------- #


def _node_text(node: Tag) -> str:
    """取节点文字并做规范化。

    搜索结果页把关键词用 <em> 高亮切碎，直接 get_text() 会得到
    「DeepSeek-<em>V4</em>」→「DeepSeek-V4」这种正确结果，但也可能出现
    「Python <em>.org</em>」→「Python .org」的假空格。
    折中做法：用空格连接各文本段，再针对中文、标点、连字符做定点去空格。
    """
    return _normalize_text(node.get_text(" ", strip=True))


_ASCII_PUNCT_BEFORE = re.compile(r"\s+([,.;:!?%\)\]\}])")
_OPEN_BRACKET = re.compile(r"([\(\[\{])\s+")
_CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff\u3000-\u303f])\s+(?=[\u4e00-\u9fff\u3000-\u303f])")
_HYPHEN_GAP = re.compile(r"(?<=[A-Za-z0-9])-\s+(?=[A-Za-z0-9])")


def _normalize_text(text: str) -> str:
    """反转义实体、压缩空白，并修掉高亮标签带来的假空格。"""
    text = unescape(text.replace("\u00a0", " ").replace("&nbsp;", " "))
    text = " ".join(text.split())
    text = _CJK_GAP.sub("", text)
    text = _ASCII_PUNCT_BEFORE.sub(r"\1", text)
    text = _OPEN_BRACKET.sub(r"\1", text)
    text = _HYPHEN_GAP.sub("-", text)
    return text.strip()


# TLD 限 2-5 个字母：避免把「https://www.deepseek...」这类被截断的文本
# 误判成域名 www.deepseek
def _is_redirect_link(url: str) -> bool:
    """判断是否是搜索站自己的跳转链（sogou /link?url=、so.com /link?m=）。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host.endswith(("sogou.com", "so.com")) and "/link" in parsed.path


_SITE_RE = re.compile(
    r"[a-zA-Z0-9][a-zA-Z0-9\-]*(?:\.[a-zA-Z0-9\-]+)*\.[a-zA-Z]{2,5}(?![a-zA-Z0-9])"
)


def _extract_site(node: Tag | None) -> str:
    """从结果页的 cite 文本里取出站点域名。

    搜狗/360 的标题链接是 `link?url=<加密串>`，域名信息只出现在 cite 里
    （形如「深度求索 https://www.deepseek.com 2026-04-24」）。抽出来给模型
    判断来源可信度，比一串加密参数有用得多。
    """
    if node is None:
        return ""
    match = _SITE_RE.search(_node_text(node))
    return match.group(0).lower() if match else ""


def _first_text(block: Tag, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        node = block.select_one(selector)
        if node is not None:
            text = _node_text(node)
            if len(text) >= 10:
                return text
    return ""


def _longest_leaf_text(block: Tag, *, exclude: str = "") -> str:
    """兜底：找块内文字最长的叶子节点当摘要（各站 class 名经常变）。"""
    best = ""
    for node in block.find_all("div"):
        if node.find("div") is not None:
            continue
        text = _node_text(node)
        if text and text != exclude and len(text) > len(best):
            best = text
    return best


def _normalize_href(href: str | None, base: str) -> str:
    href = (href or "").strip()
    if not href or href.startswith(("javascript:", "#", "mailto:")):
        return ""
    if href.startswith("//"):
        href = "https:" + href
    elif not href.startswith("http"):
        href = urljoin(base, href)
    return _strip_tracking(href)


def _decode_ddg_href(href: str) -> str:
    """DDG 的结果链接是 //duckduckgo.com/l/?uddg=<百分号编码的真实地址>，需要还原。"""
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "duckduckgo.com/l/" in href or href.startswith("/l/"):
        query = parse_qs(urlparse(href).query)
        target = query.get("uddg")
        if not target:
            return ""
        href = unquote(target[0])
    if not href.startswith("http"):
        return ""
    return _strip_tracking(href)


def _strip_tracking(url: str) -> str:
    """去掉 utm_* 等跟踪参数；顺手滤掉站点内部链接与广告跳转。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    is_redirect = parsed.path.startswith("/link")
    if not host or (any(host == blocked or host.endswith("." + blocked) for blocked in _BLOCKED_HOSTS) and not is_redirect):
        return ""
    if not parsed.query:
        return url
    pairs = parsed.query.split("&")
    kept = [
        pair
        for pair in pairs
        if pair and not pair.lower().startswith(("utm_", "spm=", "from=", "ref=", "source="))
    ]
    if len(kept) == len(pairs):
        return url
    return parsed._replace(query="&".join(kept)).geturl()


def _dedupe(results: list[SearchResult]) -> list[SearchResult]:
    seen: set[str] = set()
    unique: list[SearchResult] = []
    for item in results:
        key = (item.title.strip()[:40], item.url.rstrip("/"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _truncate(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _looks_blocked(html: str) -> bool:
    head = html[:20000].lower()
    return any(marker in head for marker in _BLOCK_MARKERS)


# --------------------------------------------------------------------------- #
# 各通道抓取
# --------------------------------------------------------------------------- #


def _fetch_toutiao(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        TOUTIAO_ENDPOINT,
        params={"keyword": query, "pd": "synthesis", "source": "search_tab"},
        headers={"Referer": "https://so.toutiao.com/"},
        timeout=settings.timeout,
        retries=1,
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    return parse_toutiao_html(html)


def _fetch_sogou(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        SOGOU_ENDPOINT,
        params={"query": query},
        headers={"Referer": "https://www.sogou.com/"},
        timeout=settings.timeout,
        retries=1,
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    if _looks_blocked(html):
        raise ToolError("返回了人机验证页面")
    return parse_sogou_html(html)


def _fetch_so360(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        SO360_ENDPOINT,
        params={"q": query},
        headers={"Referer": "https://www.so.com/"},
        timeout=settings.timeout,
        retries=1,
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    if _looks_blocked(html):
        raise ToolError("返回了人机验证页面")
    return parse_so360_html(html)


def _fetch_bing(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        BING_ENDPOINT,
        params={"q": query, "count": "10"},
        headers={"Referer": "https://www.bing.com/"},
        timeout=settings.timeout,
        retries=1,
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    return parse_bing_html(html)


def _fetch_ddg_html(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        DDG_HTML_ENDPOINT,
        params={"q": query, "kl": "wt-wt"},
        headers={"Referer": "https://duckduckgo.com/"},
        timeout=settings.timeout,
        retries=1,  # 连不通时重试只会烧时间，交给下一档
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    if _looks_blocked(html):
        raise ToolError("返回了人机验证页面")
    return parse_ddg_html(html)


def _fetch_ddg_lite(query: str, session, settings: Settings, deadline: float | None = None) -> list[SearchResult]:
    resp = http_get(
        session,
        DDG_LITE_ENDPOINT,
        params={"q": query, "kl": "wt-wt"},
        timeout=settings.timeout,
        retries=1,
        deadline=deadline,
    )
    html = decode_bytes(resp.content, resp.headers.get("Content-Type", ""))
    return parse_ddg_lite(html)


_CHANNELS = {
    "toutiao": _fetch_toutiao,
    "sogou": _fetch_sogou,
    "360": _fetch_so360,
    "bing": _fetch_bing,
    "duckduckgo": _fetch_ddg_html,
    "duckduckgo-lite": _fetch_ddg_lite,
}

# 每档计划都是一条降级链：前面的挡住了就换下一个
_PLANS = {
    "auto": ["toutiao", "bing", "360", "sogou", "duckduckgo", "duckduckgo-lite"],
    "cn": ["toutiao", "360", "sogou"],
    "toutiao": ["toutiao"],
    "sogou": ["sogou"],
    "360": ["360"],
    "bing": ["bing"],
    "ddg": ["duckduckgo", "duckduckgo-lite"],
}


def search(
    query: str,
    *,
    max_results: int = 5,
    engine: str = "auto",
    settings: Settings | None = None,
) -> SearchResponse:
    """按 engine 指定的降级链逐个通道尝试，第一个拿到结果的通道即为本次结果。"""
    settings = settings or Settings.from_env()
    query = " ".join((query or "").split())
    if not query:
        raise ToolError("query 不能为空")
    if len(query) > 300:
        query = query[:300]

    engine = (engine or "auto").strip().lower()
    if engine not in _PLANS:
        raise ToolError(f"不支持的 engine 取值：{engine}（可选 {' / '.join(_PLANS)}）")

    max_results = max(1, min(int(max_results or 5), 10))
    session = build_session(settings)
    notes: list[str] = []
    deadline = time.monotonic() + SEARCH_BUDGET_SECONDS

    for channel in _PLANS[engine]:
        if time.monotonic() >= deadline - 1.0:
            notes.append("已达搜索时间上限，未继续降级")
            break
        try:
            results = _CHANNELS[channel](query, session, settings, deadline)
        except ToolError as exc:
            notes.append(f"{channel} 失败：{exc}")
            continue
        except Exception as exc:  # noqa: BLE001 解析层异常不应中断整个工具
            notes.append(f"{channel} 解析异常：{exc.__class__.__name__}: {exc}")
            continue

        if results:
            return SearchResponse(query=query, engine=channel, results=results[:max_results], notes=notes)
        notes.append(f"{channel} 页面里没有解析到结果（可能改版或触发反爬）")

    return SearchResponse(query=query, engine="", results=[], notes=notes)


# --------------------------------------------------------------------------- #
# 工具定义
# --------------------------------------------------------------------------- #


def build_web_search_tool(settings: Settings) -> Tool:
    def handler(query: str, max_results: int = 5, engine: str = "auto") -> tuple[str, dict]:
        response = search(query, max_results=max_results, engine=engine, settings=settings)
        meta = {"engine": response.engine, "count": len(response.results)}
        return response.to_text(), meta

    return Tool(
        name="web_search",
        description=(
            "用关键词搜索公开网页，返回若干条「标题 + 链接 + 摘要」。"
            "适合在不知道具体网址时先定位信息源；拿到链接后再用 web_fetch 读正文。"
            "默认 auto（头条→Bing→360→搜狗 自动降级），国内网络下头条最稳。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词，尽量具体（主体 + 限定词），例如「2026 数据爬虫 法律边界」",
                },
                "max_results": {
                    "type": "integer",
                    "description": "返回结果条数，1-10，默认 5",
                    "default": 5,
                },
                "engine": {
                    "type": "string",
                    "description": "auto（默认，头条→bing→360→搜狗 自动降级）/ toutiao / cn / sogou / 360 / bing / ddg",
                    "enum": ["auto", "toutiao", "cn", "sogou", "360", "bing", "ddg"],
                    "default": "auto",
                },
            },
            "required": ["query"],
        },
        handler=handler,
    )
