"""HTTP 公共层：会话、UA 轮换、同域限速、失败重试、编码解码。

放在一处是为了让 web_search / web_fetch 共用同一套「像人但守规矩」的请求策略：
  - 轮换 UA，避免单一指纹被整页判定为爬虫；
  - 同一域名最小间隔，避免把人家站点打崩；
  - 429 / 5xx / 超时按指数退避重试；
  - 编码先看响应头，再猜 UTF-8 / GB18030，中文站点不乱码。
"""

from __future__ import annotations

import random
import threading
import time
from http import HTTPStatus
from urllib.parse import urlparse

import requests

from ..config import Settings
from .base import ToolError

UA_POOL = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
)

ACCEPT_HTML = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)

MIN_HOST_INTERVAL = 1.0  # 同一域名两次请求的最小间隔（秒）

_host_last_hit: dict[str, float] = {}
_host_lock = threading.Lock()


def build_session(settings: Settings, *, accept: str = ACCEPT_HTML) -> requests.Session:
    session = requests.Session()
    session.trust_env = settings.trust_env
    session.headers.update(
        {
            "User-Agent": random.choice(UA_POOL),
            "Accept": accept,
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
    )
    if settings.proxy:
        session.proxies.update({"http": settings.proxy, "https": settings.proxy})
    return session


def _respect_host_interval(host: str) -> None:
    """同域限速：保证两次请求间隔不小于 MIN_HOST_INTERVAL。"""
    if not host:
        return
    with _host_lock:
        now = time.monotonic()
        last = _host_last_hit.get(host, 0.0)
        wait = MIN_HOST_INTERVAL - (now - last)
        if wait > 0:
            time.sleep(min(wait, MIN_HOST_INTERVAL))
        _host_last_hit[host] = time.monotonic()


def http_get(
    session: requests.Session,
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    timeout: int = 20,
    retries: int = 3,
    stream: bool = False,
    deadline: float | None = None,
) -> requests.Response:
    """GET 一个 URL，带限速 + 退避重试。非 2xx 抛 ToolError（信息面向模型可读）。

    deadline（time.monotonic 时间点）用于「整题预算」：快到点了就不再重试，
    宁可早失败把控制权交回 agent，也不要卡在一个站点上烧掉几十秒。
    """
    host = urlparse(url).hostname or ""
    last_error = ""

    for attempt in range(retries):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 1.0:
            raise ToolError(f"抓取 {url} 失败：时间预算已用尽")
        call_timeout = timeout if remaining is None else max(2.0, min(timeout, remaining))

        _respect_host_interval(host)
        try:
            resp = session.get(
                url,
                params=params,
                headers=headers,
                timeout=call_timeout,
                stream=stream,
                allow_redirects=True,
            )
        except requests.Timeout:
            last_error = f"请求超时（{timeout}s）"
        except requests.RequestException as exc:
            last_error = f"网络错误：{exc.__class__.__name__}"
        else:
            if resp.status_code < 400:
                return resp

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                if deadline is not None and deadline - time.monotonic() < 3.0:
                    raise ToolError(f"抓取 {url} 失败：HTTP {resp.status_code}，时间预算已用尽")
                time.sleep(1.2 * (2**attempt) + random.uniform(0, 0.4))
                last_error = f"HTTP {resp.status_code}"
                continue

            raise ToolError(_describe_http_error(resp.status_code))

        if attempt < retries - 1:
            if deadline is not None and deadline - time.monotonic() < 3.0:
                break
            time.sleep(0.8 * (attempt + 1))

    raise ToolError(f"抓取 {url} 失败：{last_error}，重试 {retries} 次仍未成功")


def _describe_http_error(status: int) -> str:
    mapping = {
        400: "目标站点认为请求不合法（400）",
        401: "目标页面需要登录（401），本工具不处理登录态",
        403: "目标站点拒绝了本次请求（403），可能需要 Cookie 或已封禁机房 IP",
        404: "页面不存在（404），请确认 URL",
        410: "页面已永久移除（410）",
        451: "因法律原因不可访问（451）",
    }
    if status in mapping:
        return mapping[status]
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return "被目标站点限流（429），请降低频率后重试"
    if status >= 500:
        return f"目标站点服务端错误（{status}），可稍后重试"
    return f"目标站点返回 HTTP {status}"


def decode_bytes(raw: bytes, content_type: str = "") -> str:
    """按 响应头 charset → UTF-8 → GB18030 → Latin-1 的顺序解码。"""
    declared = ""
    if "charset=" in content_type.lower():
        declared = content_type.lower().split("charset=", 1)[1].split(";")[0].strip().strip('"')

    candidates = [declared, "utf-8", "gb18030"]
    for encoding in candidates:
        if not encoding:
            continue
        try:
            return raw.decode(encoding, errors="strict")
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")
