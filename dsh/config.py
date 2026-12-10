"""配置层：环境变量 / .env → 不可变的 Settings 对象。

设计原则：配置只在一个地方读环境变量，其余模块一律接收 Settings，
这样测试时直接构造 Settings 就能脱离真实环境。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:  # python-dotenv 是可选依赖，缺失时退化为只读真实环境变量
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"

# 一个足够“像浏览器”的默认 UA，抓公开搜索结果页时不容易被直接拒绝
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def load_env(path: str | Path | None = None) -> Path | None:
    """加载 .env（若存在）。返回实际加载的文件路径。"""
    if load_dotenv is None:  # pragma: no cover
        return None
    env_path = Path(path) if path else Path.cwd() / ".env"
    if env_path.is_file():
        load_dotenv(env_path, override=False)
        return env_path
    return None


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _get_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """一次运行所需的全部配置。"""

    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    temperature: float = 0.3
    max_tokens: int = 2048
    max_steps: int = 8
    timeout: int = 20
    # 单次模型请求的读超时（秒）。0 表示按 timeout 自动推算。
    # 评测平台给的单题预算很紧，需要比交互模式更短的等待，否则一次慢响应就吃掉整题。
    llm_timeout: float = 0.0
    proxy: str = ""
    user_agent: str = DEFAULT_USER_AGENT
    respect_robots: bool = False
    # 是否读取系统代理环境变量（HTTP_PROXY / HTTPS_PROXY）。
    # 评测平台需要可复现的直连，所以 bench 模式会关掉它。
    trust_env: bool = True
    mock: bool = False

    # ---------- 构造 ----------

    @classmethod
    def from_env(cls, *, mock: bool = False) -> "Settings":
        return cls(
            api_key=os.getenv("DSH_API_KEY", "") or os.getenv("DEEPSEEK_API_KEY", ""),
            base_url=os.getenv("DSH_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            model=os.getenv("DSH_MODEL", DEFAULT_MODEL),
            temperature=_get_float("DSH_TEMPERATURE", 0.3),
            max_tokens=_get_int("DSH_MAX_TOKENS", 2048, minimum=64),
            max_steps=_get_int("DSH_MAX_STEPS", 8, minimum=1),
            timeout=_get_int("DSH_TIMEOUT", 20, minimum=3),
            proxy=os.getenv("DSH_PROXY", ""),
            user_agent=os.getenv("DSH_USER_AGENT", DEFAULT_USER_AGENT),
            respect_robots=_get_bool("DSH_RESPECT_ROBOTS", False),
            mock=mock,
        )

    # ---------- 派生信息 ----------

    @property
    def chat_url(self) -> str:
        """拼接 OpenAI 兼容的 chat/completions 端点（容忍 base_url 是否带 /v1）。"""
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key.strip())

    @property
    def masked_key(self) -> str:
        key = self.api_key.strip()
        if not key:
            return "(未配置)"
        if len(key) <= 10:
            return key[:3] + "***"
        return f"{key[:6]}...{key[-4:]}"
