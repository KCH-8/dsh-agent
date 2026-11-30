"""web_fetch：抓单个网页并抽取干净正文，喂给模型读。

和「直接把 HTML 丢给模型」的区别：
  - 去掉 script/style/nav/footer/侧栏/评论区等噪音，token 至少省一半；
  - 保留标题层级、列表、表格、代码块，模型更容易读懂结构；
  - 结果做字节上限 + 字符上限双重截断，避免一次抓爆上下文；
  - 域名解析后校验 IP，拒绝内网地址（防 SSRF）。
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from ..config import Settings
from .base import Tool, ToolError
from .net import build_session, decode_bytes, http_get

MAX_BYTES = 3 * 1024 * 1024  # 单页最多读 3MB，防止被大文件拖死
DEFAULT_MAX_CHARS = 6000
MAX_CHARS_LIMIT = 20000
MAX_REDIRECT_HOPS = 2  # 跳转壳页最多跟两跳（搜索结果 → 站点 → 站内跳转）

# 纯文本类内容直接返回（不做 DOM 清洗）
_PLAIN_TYPES = (
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/tab-separated-values",
    "application/json",
    "application/xml",
    "text/xml",
)

# 整块删除的标签
_SKIP_TAGS = [
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "canvas",
    "iframe",
    "form",
    "button",
    "select",
    "input",
    "nav",
    "footer",
    "aside",
    "header",
    "dialog",
]

# 通过 class/id 识别的噪音区块
_JUNK_SELECTORS = [
    ".nav",
    ".navbar",
    ".navigation",
    ".menu",
    ".footer",
    ".sidebar",
    ".side-bar",
    ".comment",
    ".comments",
    ".share",
    ".social",
    ".related",
    ".recommend",
    ".breadcrumb",
    ".advert",
    ".advertisement",
    ".ads",
    ".cookie",
    ".toolbar",
    ".pagination",
    ".pager",
    "[role='navigation']",
    "[role='banner']",
    "[role='complementary']",
    "[aria-hidden='true']",
]

_HEADING_RE = re.compile(r"^h([1-6])$")

# 跳转壳页的两种写法：JS 赋值 / meta refresh
_JS_REDIRECT_RE = re.compile(
    r"""location\s*(?:\.href\s*)?(?:=|\.replace\(\s*|\.assign\(\s*)\s*["']([^"'\s<>]+)["']""",
    re.I,
)
_META_TAG_RE = re.compile(r"<meta[^>]*>", re.I)
_META_URL_RE = re.compile(r"""url\s*=\s*["']?([^"'\s>]+)""", re.I)

# class/id 里出现这些词、且自身内容很短、又不含段落的元素，基本是分享/推荐/广告组件
_NOISE_TOKENS = {
    "share",
    "social",
    "ad",
    "ads",
    "advert",
    "advertisement",
    "comment",
    "comments",
    "recommend",
    "related",
    "footer",
    "sidebar",
    "qrcode",
    "toolbar",
    "breadcrumb",
    "pagination",
    "pager",
    "copyright",
    "promo",
    "subscribe",
    "newsletter",
    "banner",
    "hot",
    "rank",
    "nav",
    "menu",
}
_TOKEN_SPLIT = re.compile(r"[\s_\-]+")


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    content_type: str
    title: str
    text: str
    truncated: bool
    total_chars: int

    def to_text(self) -> str:
        header = [
            f"URL：{self.final_url}" + (f"（由 {self.url} 重定向）" if self.final_url != self.url else ""),
            f"状态：{self.status}　类型：{self.content_type or '未知'}",
        ]
        if self.title:
            header.append(f"标题：{self.title}")
        size = f"正文 {self.total_chars} 字符"
        if self.truncated:
            size += f"，已截断到 {len(self.text)} 字符"
        header.append(size)
        header.append("-" * 60)
        return "\n".join(header) + "\n" + self.text


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def fetch(
    url: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    settings: Settings | None = None,
) -> FetchResult:
    settings = settings or Settings.from_env()
    url = _normalize_url(url)
    max_chars = max(500, min(int(max_chars or DEFAULT_MAX_CHARS), MAX_CHARS_LIMIT))

    session = build_session(settings)
    hop_url = url

    # 跳转壳页最多跟 MAX_REDIRECT_HOPS 跳；每一跳都重新做安全与 robots 检查
    for hop in range(MAX_REDIRECT_HOPS + 1):
        _assert_public_url(hop_url)

        if settings.respect_robots and not _robots_allows(hop_url, settings):
            raise ToolError(
                f"robots.txt 不允许抓取 {hop_url}。"
                "（可用 DSH_RESPECT_ROBOTS=false 关闭该检查，但请自行确认使用场景合规）"
            )

        response = http_get(
            session,
            hop_url,
            timeout=settings.timeout,
            stream=True,
            headers={"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8"},
        )
        try:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            _guard_content_type(hop_url, content_type)
            raw = _read_limited(response, MAX_BYTES)
            final_url = response.url or hop_url
            status = response.status_code
            charset_header = response.headers.get("Content-Type", "")
        finally:
            response.close()

        if _is_plain_type(content_type):
            text = decode_bytes(raw, charset_header)
            result_text, truncated = _truncate(text, max_chars)
            return FetchResult(
                url=url,
                final_url=final_url,
                status=status,
                content_type=content_type,
                title="",
                text=result_text,
                truncated=truncated,
                total_chars=len(text),
            )

        html = decode_bytes(raw, charset_header)

        # 搜索引擎结果页的链接多是壳页，正文只有一行 location.replace("真实地址")
        target = _redirect_target(html, final_url)
        if target and target != hop_url:
            if hop < MAX_REDIRECT_HOPS:
                hop_url = target
                continue
            raise ToolError(f"连续跳转超过 {MAX_REDIRECT_HOPS} 次，放弃抓取：{url}")

        title, text = html_to_text(html, final_url)
        if not text:
            raise ToolError(
                "页面里没抽到正文：可能是纯前端渲染（需要 JS）或内容是图片。"
                "可以换一个静态页面，或用 web_search 找该主题的其他来源。"
            )
        result_text, truncated = _truncate(text, max_chars)
        return FetchResult(
            url=url,
            final_url=final_url,
            status=status,
            content_type=content_type or "text/html",
            title=title,
            text=result_text,
            truncated=truncated,
            total_chars=len(text),
        )

    raise ToolError(f"连续跳转超过 {MAX_REDIRECT_HOPS} 次，放弃抓取：{url}")


def _is_plain_type(content_type: str) -> bool:
    return (
        content_type in _PLAIN_TYPES
        or content_type.endswith("+json")
        or content_type.endswith("+xml")
    )


def _redirect_target(html: str, base_url: str) -> str | None:
    """识别「跳转中间页」，取出真实目标地址；正常页面返回 None。

    搜狗 / 360 的结果链接形如 `.../link?url=hedJj...`（加密参数，解不出来），
    服务端只返回一个几百字节的壳页：
        window.location.replace("https://真实文章")
        <noscript><meta http-equiv="refresh" content="0;URL='https://真实文章'"></noscript>
    不跟这一跳，抽正文永远是空的。

    判定要同时满足「页面很小」和「可见文字几乎为零」，避免把正常首页的
    跳转脚本误判成壳页。
    """
    if len(html) > 4096:
        return None

    visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", html, flags=re.S | re.I)
    if len(" ".join(visible.split())) > 80:
        return None

    target = None
    match = _JS_REDIRECT_RE.search(html)
    if match:
        target = match.group(1)
    else:
        # meta refresh 的属性顺序不固定，整标签取出再判断
        for tag in _META_TAG_RE.findall(html):
            if "refresh" not in tag.lower():
                continue
            inner = _META_URL_RE.search(tag)
            if inner:
                target = inner.group(1)
                break

    if not target:
        return None

    absolute = urljoin(base_url, target.strip())
    if not absolute.lower().startswith(("http://", "https://")):
        return None
    return absolute


# --------------------------------------------------------------------------- #
# HTML → Markdown 风格纯文本
# --------------------------------------------------------------------------- #


def html_to_text(html: str, base_url: str = "") -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")

    title = ""
    if soup.title is not None:
        title = _clean_inline(soup.title.get_text(" ", strip=True))

    for tag in soup(_SKIP_TAGS):
        tag.decompose()
    for selector in _JUNK_SELECTORS:
        try:
            for node in soup.select(selector):
                node.decompose()
        except Exception:  # noqa: BLE001 极端畸形 HTML 下选择器可能报错，跳过即可
            continue

    _drop_noise_by_class(soup)

    root = _pick_content_root(soup)
    lines: list[str] = []
    _walk(root, lines, base_url)
    return title, _tidy(lines)


def _drop_noise_by_class(soup: BeautifulSoup) -> None:
    """按 class/id 语义删除小体积噪音块（分享栏、推荐位、广告位）。

    三条同时满足才删，避免误伤正文：
      1. class/id 分词后命中噪音词；
      2. 自身文本量不大（>300 字符的多半是正文容器）；
      3. 内部没有成段文字（少量 <p> 的分享/扫码块允许删）。
    """
    for node in list(soup.find_all(True)):
        if getattr(node, "decomposed", False):
            continue
        raw = " ".join(node.get("class") or []) + " " + (node.get("id") or "")
        if not raw.strip():
            continue
        tokens = {token for token in _TOKEN_SPLIT.split(raw.lower()) if token}
        if not (tokens & _NOISE_TOKENS):
            continue
        text_len = len(node.get_text(" ", strip=True))
        if text_len > 300 or (text_len > 120 and node.find("p") is not None):
            continue
        node.decompose()


def _pick_content_root(soup: BeautifulSoup) -> Tag:
    """选出「正文最集中」的容器：优先 article/main，其次文本密度最高的块。"""
    body = soup.body or soup
    scored: list[tuple[Tag, float]] = []
    for node in soup.find_all(["article", "main", "div", "section"]):
        scored.append((node, _text_score(node)))

    if not scored:
        return body

    best_node, best_score = max(scored, key=lambda pair: pair[1])
    if best_score < 300:
        return body

    for tag_name in ("article", "main"):
        for node in soup.find_all(tag_name):
            if _text_score(node) >= best_score * 0.6:
                return node
    return best_node


def _text_score(node: Tag) -> float:
    """段落文字越多、链接文字越少，越像正文。"""
    paragraph_chars = sum(len(p.get_text(" ", strip=True)) for p in node.find_all("p"))
    link_chars = sum(len(a.get_text(" ", strip=True)) for a in node.find_all("a"))
    return paragraph_chars - link_chars * 0.6


def _walk(node: Tag | NavigableString, lines: list[str], base_url: str) -> None:
    if isinstance(node, NavigableString):
        text = _clean_inline(str(node))
        if text:
            lines.append(text)
        return
    if not isinstance(node, Tag):
        return

    name = (node.name or "").lower()
    if name in ("script", "style", "noscript", "template"):
        return

    heading = _HEADING_RE.match(name)
    if heading:
        text = _inline(node, base_url)
        if text:
            lines.append("\n" + "#" * int(heading.group(1)) + " " + text + "\n")
        return

    if name == "p":
        text = _inline(node, base_url)
        if text:
            lines.append("\n" + text + "\n")
        return

    if name == "li":
        text = _inline(node, base_url)
        if text:
            lines.append("- " + text)
        for sub in node.find_all(["ul", "ol"], recursive=False):
            _walk(sub, lines, base_url)
        return

    if name == "pre":
        code = node.get_text("\n", strip=False).strip("\n")
        if code.strip():
            lines.append("\n```\n" + code + "\n```\n")
        return

    if name == "blockquote":
        text = _inline(node, base_url)
        if text:
            lines.append("\n> " + text.replace("\n", "\n> ") + "\n")
        return

    if name == "table":
        for row in node.find_all("tr"):
            cells = [_inline(cell, base_url) for cell in row.find_all(["th", "td"])]
            row_text = " | ".join(cell for cell in cells if cell)
            if row_text:
                lines.append(row_text)
        return

    if name == "br":
        lines.append("\n")
        return

    if name == "hr":
        lines.append("\n---\n")
        return

    for child in node.children:
        _walk(child, lines, base_url)


def _inline(node: Tag, base_url: str) -> str:
    """把行内内容压成一行：保留文字、短链接、图片 alt，丢弃样式噪音。"""
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, NavigableString):
            text = _clean_inline(str(child))
            if text:
                parts.append(text)
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name in ("script", "style", "noscript"):
            continue
        if name == "br":
            parts.append("\n")
        elif name == "a":
            text = _clean_inline(child.get_text(" ", strip=True))
            href = (child.get("href") or "").strip()
            absolute = urljoin(base_url, href) if href else ""
            if text and absolute.startswith("http") and len(text) < 80:
                parts.append(f"[{text}]({absolute})")
            elif text:
                parts.append(text)
        elif name == "img":
            alt = _clean_inline(child.get("alt") or "")
            if alt:
                parts.append(f"[图: {alt}]")
        else:
            nested = _inline(child, base_url)
            if nested:
                parts.append(nested)
    return _collapse("".join(parts))


def _clean_inline(text: str) -> str:
    return _collapse(text.replace("\u00a0", " "))


def _collapse(text: str) -> str:
    text = re.sub(r"[ \t\r\f\v]+", " ", text or "")
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


def _tidy(lines: list[str]) -> str:
    text = "\n".join(lines)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > limit * 0.6:  # 尽量在段落边界断开
        cut = cut[:newline]
    return cut.rstrip() + "\n\n…（正文已截断，以下内容未抓取）", True


# --------------------------------------------------------------------------- #
# 抓取前后的安全与礼貌检查
# --------------------------------------------------------------------------- #


def _normalize_url(url: str) -> str:
    url = (url or "").strip().strip("<>\"'")
    if not url:
        raise ToolError("url 不能为空")
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url.lstrip("/")
    return url


def _assert_public_url(url: str) -> None:
    """拒绝非 http(s)、本机、内网、保留地址，避免被诱导去扫内网。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ToolError("只支持 http / https 链接")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ToolError("URL 里没有解析出域名")

    if host in {"localhost", "localhost.localdomain", "ip6-localhost"} or host.endswith(".local"):
        raise ToolError("拒绝访问本机地址")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ToolError(f"域名解析失败：{host}") from exc

    for info in infos:
        raw_ip = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ToolError(f"拒绝访问内网或保留地址：{host} → {ip}")


def _guard_content_type(url: str, content_type: str) -> None:
    if content_type == "application/pdf" or url.lower().split("?")[0].endswith(".pdf"):
        raise ToolError(
            "这是 PDF，本工具只解析 HTML/纯文本。"
            "若必须读 PDF，请先下载后离线解析，或改用该内容的网页版本。"
        )
    if content_type.startswith("image/"):
        raise ToolError("这是图片，无法抽取文字（本工具不含 OCR）")
    if content_type.startswith(("audio/", "video/")):
        raise ToolError("这是音视频文件，无法抽取文字")


def _read_limited(response: requests.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= limit:
            break
    return b"".join(chunks)[:limit]


_robots_cache: dict[str, RobotFileParser | None] = {}


def _robots_allows(url: str, settings: Settings) -> bool:
    """按 UA 检查 robots.txt。取不到 robots.txt 时按「允许」处理（与主流爬虫一致）。"""
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    if base not in _robots_cache:
        parser = RobotFileParser()
        parser.set_url(base + "/robots.txt")
        try:
            resp = requests.get(
                base + "/robots.txt",
                headers={"User-Agent": settings.user_agent},
                timeout=5,
            )
            if resp.status_code < 400:
                parser.parse(resp.text.splitlines())
            else:
                parser = None  # type: ignore[assignment]
        except requests.RequestException:
            parser = None  # type: ignore[assignment]
        _robots_cache[base] = parser

    parser = _robots_cache[base]
    if parser is None:
        return True
    return parser.can_fetch(settings.user_agent or "*", url)


# --------------------------------------------------------------------------- #
# 工具定义
# --------------------------------------------------------------------------- #


def build_web_fetch_tool(settings: Settings) -> Tool:
    def handler(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, dict]:
        result = fetch(url, max_chars=max_chars, settings=settings)
        meta = {
            "final_url": result.final_url,
            "status": result.status,
            "chars": result.total_chars,
            "truncated": result.truncated,
        }
        return result.to_text(), meta

    return Tool(
        name="web_fetch",
        description=(
            "抓取一个网页并返回抽取后的正文（已去除导航/广告/脚本，保留标题、列表、表格）。"
            "需要某条链接的具体内容、数据或原文表述时使用。"
            "单页默认最多返回 6000 字符，可通过 max_chars 调整。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要抓取的完整网址，必须以 http:// 或 https:// 开头",
                },
                "max_chars": {
                    "type": "integer",
                    "description": f"正文最大字符数，{500}-{MAX_CHARS_LIMIT}，默认 {DEFAULT_MAX_CHARS}",
                    "default": DEFAULT_MAX_CHARS,
                },
            },
            "required": ["url"],
        },
        handler=handler,
    )
