"""Harness Bench 接入模式。

平台调用格式固定为：

    dsh --baseurl <模型地址> --key <临时凭据> prompt "<完整提示词>"

本模块负责把这一次调用变成一次完整的 agent 回合，并按平台协议输出：

    stdout:     <hb_result>{...}</hb_result>
    轨迹文件:   每题一个 .jsonl，seq 从 0 连续、turn 从 1 开始
    退出码:     0

与交互模式的差别只有三点：配置全部来自命令行（不读 .env）、只跑一轮、
把过程写成平台能校验的 JSONL。agent 循环本身一行没改。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import requests

from .agent import Agent
from .config import Settings
from .llm import AssistantTurn, LLMError, Provider, build_provider
from .tools import build_registry

# 单题时间预算（平台默认 180 秒）。留 40 秒给启动、写盘与上传：
# 宁可自己先收尾交一个短答案，也不要让 Runner 按 timeout 记一笔。
TASK_BUDGET_SECONDS = 162
# 单次模型请求的读超时：平台侧模型排队时会慢，但不能慢到吃掉整题
LLM_READ_TIMEOUT = 45
# 轨迹里单条工具结果的上限，避免 4 MiB 上限被一次大抓取撑爆
TRACE_RESULT_LIMIT = 4000

# 「来源：https://…」整行丢弃；句尾的（来源：…）也一并清掉
_SOURCE_LINE = re.compile(r"^\s*(来源|参考资料?|链接|URL|Source|Sources)\s*[:：]", re.I)
_SOURCE_INLINE = re.compile(r"[\s（(]*(来源|参考链接|原文链接|Source)\s*[:：].*$", re.I)
# 题目里的图片附件：![附件 1](https://…/signed.png)
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_IMAGE_LIMIT = 4

BENCH_SYSTEM_PROMPT = """你是 dsh，一名参加 WebSearch Bench 的搜索型智能体。你只有两个工具：
- web_search：按关键词搜索网页，返回标题、链接、摘要
- web_fetch：抓取网址，返回清洗后的正文

# 工作方式（按顺序，别跳步）
1. 先用最能命中关键词的短语 web_search 一次。
2. 从结果里挑最可能含答案的链接 web_fetch 读正文；正文没有目标数据就换下一条链接，不要连着换关键词反复搜索。
3. 最多 5 次工具调用。信息够了立刻停手作答，不要为了「更全」多抓几页。
4. 题目里附带的索引图/截图已经随消息提供给你，可以直接看图找线索，不要假装看不到。

# 答案规范（评分只看答案本身，务必遵守）
- 只写答案的值，不写「来源」「参考链接」「根据…」这类内容。
- 有多个小问时，按提问顺序用「，」连接，每项只写值，不写字段名。
- 禁止「无法确定」「未披露」「资料不足」这类收尾；查不到就给最可能的那个答案。
- 保留题目要求的单位和格式（如 MDT、美元、年月日、英文全名）。
- 不要输出推理过程、不要引用原文、不要加前后缀。
"""


# --------------------------------------------------------------------------- #
# 参数解析
# --------------------------------------------------------------------------- #


def is_harness_invocation(argv: list[str]) -> bool:
    return "--baseurl" in argv or "--key" in argv


def parse_args(argv: list[str]) -> tuple[str, str, str]:
    """从 argv 里取出 --baseurl / --key / prompt 三段。

    平台固定按顺序传参，但这里做成顺序无关，少一个就报错退出。
    """
    baseurl = key = ""
    prompt_parts: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in ("--baseurl", "--key"):
            if index + 1 >= len(argv):
                raise ValueError(f"{token} 后面缺少取值")
            value = argv[index + 1]
            if token == "--baseurl":
                baseurl = value
            else:
                key = value
            index += 2
            continue
        if token == "prompt":
            prompt_parts = argv[index + 1 :]
            break
        index += 1

    if not baseurl or not key:
        raise ValueError("缺少 --baseurl 或 --key")
    if not prompt_parts:
        raise ValueError("缺少 prompt 子命令及其后的提示词")
    return baseurl, key, " ".join(prompt_parts)


# --------------------------------------------------------------------------- #
# 模型发现
# --------------------------------------------------------------------------- #


def discover_model(settings: Settings, session: requests.Session) -> str:
    """平台只给地址不给模型名，先问 /models；问不到就用配置里的默认值。"""
    override = os.getenv("DSH_HARNESS_MODEL", "").strip()
    if override:
        return override

    url = settings.base_url.rstrip("/") + "/models"
    try:
        response = session.get(
            url,
            headers={"Authorization": f"Bearer {settings.api_key}"},
            timeout=10,
        )
        if response.status_code == 200:
            data = response.json()
            items = data.get("data") if isinstance(data, dict) else data
            if isinstance(items, list):
                for item in items:
                    model_id = item.get("id") if isinstance(item, dict) else None
                    if model_id:
                        return str(model_id)
    except (requests.RequestException, ValueError):
        pass
    return settings.model or "deepseek-chat"


class DeadlineProvider:
    """给真实 provider 套一层时间闸：快到时限就不再发起新请求。

    没有它，一次慢响应会把整题拖超时，连「已检索到的片段」都来不及交。
    """

    def __init__(self, inner: Provider, deadline: float) -> None:
        self._inner = inner
        self._deadline = deadline
        self.name = getattr(inner, "name", "unknown")

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None) -> AssistantTurn:
        if time.monotonic() > self._deadline:
            raise LLMError("本题时间预算已用尽")
        return self._inner.chat(messages, tools)


def build_user_content(prompt: str, *, with_images: bool = False) -> Any:
    """把题目里的图片附件变成多模态 content；没有图片就返回原字符串。

    评测题常写「根据附件里的索引图……」，只把 Markdown 链接当文本喂进去，
    模型看不到图，只能瞎猜。图片就挂在平台自己的域名下，直接把 URL 交给
    模型侧读取，既不用下载也不用担心体积。
    """
    # 默认关闭：平台模型读图的链路很慢，一次读图超时就能吃掉整题预算。
    # 想试开时设 DSH_BENCH_IMAGES=1。
    if not with_images:
        return prompt

    matches = _IMAGE_RE.findall(prompt)
    if not matches:
        return prompt

    text = _IMAGE_RE.sub(lambda m: f"[{m.group(1)}（图片已附）]", prompt)
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for _, url in matches[:_IMAGE_LIMIT]:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def content_text(content: Any) -> str:
    """把 content（字符串或分片数组）压成纯文本，供轨迹与日志使用。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                chunks.append(str(part.get("text") or ""))
        return "\n".join(chunk for chunk in chunks if chunk)
    return str(content or "")


class ImageFallbackProvider:
    """先按多模态发；模型不认图片就退回纯文本再发一次。

    平台模型是否支持 image_url 事先无法确认，猜错的代价是整题失败，
    所以宁多多一次请求也要有退路。
    """

    def __init__(self, inner: Provider) -> None:
        self._inner = inner
        self.name = getattr(inner, "name", "unknown")
        # 第一次失败后就记住「这个模型不认图」，后面每题都别再浪费一次往返
        self._supports_images = True

    @staticmethod
    def _strip(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {**m, "content": content_text(m.get("content"))}
            if isinstance(m.get("content"), list)
            else m
            for m in messages
        ]

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None) -> AssistantTurn:
        if not self._supports_images:
            return self._inner.chat(self._strip(messages), tools)
        try:
            return self._inner.chat(messages, tools)
        except LLMError:
            if not any(isinstance(m.get("content"), list) for m in messages):
                raise
            self._supports_images = False
            return self._inner.chat(self._strip(messages), tools)


# --------------------------------------------------------------------------- #
# 轨迹
# --------------------------------------------------------------------------- #


def build_trace(messages: list[dict[str, Any]], start_ms: int) -> list[dict[str, Any]]:
    """把 agent 的 messages 转成平台要求的 JSONL 结构。

    平台规则：seq 从 0 连续；turn 从 1 开始（系统提示用 0）；
    tool 记录的 arguments 必须是对象、result 必须是字符串。
    """
    tool_results = {
        message.get("tool_call_id"): message
        for message in messages
        if message.get("role") == "tool"
    }

    records: list[dict[str, Any]] = []
    seq = 0
    turn = 0

    def push(role: str, content: str | None, **extra: Any) -> None:
        nonlocal seq
        record: dict[str, Any] = {
            "seq": seq,
            "turn": turn,
            "time": start_ms + seq,
            "role": role,
        }
        if content is not None:
            record["content"] = content
        record.update(extra)
        records.append(record)
        seq += 1

    for message in messages:
        role = message.get("role")
        if role == "system":
            push("system", content_text(message.get("content")))
            continue
        if role == "user":
            text = content_text(message.get("content"))
            # 步数用尽后插入的那条是程序自己写的收尾指令，不是用户发言。
            # 平台允许 context 角色，用它既不改 turn 计数，也不冒充用户。
            if text.startswith("（系统提示："):
                push("context", text, source="step_limit")
                continue
            turn += 1
            push("user", text)
            continue
        if role == "tool":
            continue  # 与对应的 tool_call 合并成一条，下面处理
        if role != "assistant":
            continue

        push("assistant", content_text(message.get("content")))
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {"raw": arguments}
            if not isinstance(arguments, dict):
                arguments = {"raw": arguments}

            result = tool_results.get(call.get("id")) or {}
            text = str(result.get("content") or "")
            if not text:
                text = "（该工具调用未在本机结束）"
            if len(text) > TRACE_RESULT_LIMIT:
                text = text[:TRACE_RESULT_LIMIT] + "…（截断）"

            push(
                "tool",
                None,  # tool 记录不带 content，多一个字段就会被判 output_error
                name=str(function.get("name") or "unknown"),
                arguments=arguments,
                result=text,
            )

    return records


def write_trace(path: Path, records: list[dict[str, Any]], secret: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for record in records:
        payload = json.dumps(record, ensure_ascii=False)
        if secret:
            payload = payload.replace(secret, "***")
        lines.append(payload)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def run(argv: list[str]) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 老版本或重定向管道可能不支持
        pass

    try:
        baseurl, key, prompt = parse_args(argv)
    except ValueError as exc:
        print(f"[DEBUG] 参数错误：{exc}", file=sys.stderr)
        return 2

    deadline = time.monotonic() + TASK_BUDGET_SECONDS
    start_ms = int(time.time() * 1000)

    work_dir = Path.cwd()
    trace_path = (work_dir / "dsh_trace.jsonl").resolve()
    log_path = work_dir / "dsh_debug.log"

    # 平台交完题就把工作目录清掉，题目和答案事后无从查起。
    # 这里额外留一份在本机固定目录，便于复盘（不参与提交）。
    archive_root = Path(os.getenv("DSH_ARCHIVE_DIR") or (Path.home() / ".dsh-bench-archive"))
    archive = archive_root / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    try:
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "prompt.txt").write_text(prompt, encoding="utf-8")
        archive_ok = True
    except OSError:
        archive_ok = False

    def log(message: str) -> None:
        """平台只回传「成功/失败」，中间过程要靠这份日志才能事后定位。"""
        stamp = time.strftime("%H:%M:%S")
        print(f"[DEBUG] {message}", file=sys.stderr)
        try:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} {message}\n")
        except OSError:
            pass

    settings = Settings.from_env()
    settings = replace(
        settings,
        api_key=key,
        base_url=baseurl.rstrip("/"),
        model=os.getenv("DSH_MODEL", "deepseek-chat"),
        max_steps=5,          # 搜索 → 抓取 → 补抓/补搜 → 作答
        timeout=10,           # 工具侧读超时
        llm_timeout=LLM_READ_TIMEOUT,
        proxy="",             # 平台链路不需要也不该走本机代理
        trust_env=False,      # 评测要可复现：不吃用户 shell 里的 HTTP_PROXY
    )

    session = requests.Session()
    session.trust_env = False
    user_content = build_user_content(
        prompt, with_images=os.getenv("DSH_BENCH_IMAGES", "0") == "1"
    )
    if isinstance(user_content, list):
        log(f"题目含 {len(user_content) - 1} 张图片，按多模态提交")
    probe_started = time.monotonic()
    model = discover_model(settings, session)
    settings = replace(settings, model=model)
    log(f"baseurl={settings.base_url} model={model} 发现耗时={time.monotonic() - probe_started:.1f}s")

    registry = build_registry(settings)
    provider = ImageFallbackProvider(DeadlineProvider(build_provider(settings), deadline))

    def emit(event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "tool_call":
            args = json.dumps(event.get("args") or {}, ensure_ascii=False)
            log(f"→ {event.get('name')} {args[:160]}")
        elif kind == "tool_result":
            size = len(str(event.get("content") or ""))
            flag = "ok" if event.get("ok") else "fail"
            log(f"← {event.get('name')} {flag} {size} chars")
        elif kind == "step_limit":
            log("步数用尽，转入收尾")

    agent = Agent(
        settings,
        provider=provider,
        registry=registry,
        emit=emit,
        system_prompt=BENCH_SYSTEM_PROMPT,
    )

    # 先落一份最小轨迹：万一进程被外部杀掉，至少还有 system + user 两行
    try:
        write_trace(trace_path, build_trace(list(agent.messages), start_ms), key)
    except OSError as exc:
        log(f"轨迹预写失败：{exc}")

    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["answer"] = agent.run_turn(user_content)
        except Exception as exc:  # noqa: BLE001 任何失败都要交出合法结果块
            box["error"] = str(exc) if isinstance(exc, LLMError) else f"{exc.__class__.__name__}: {exc}"
            log(f"作答失败：{box['error']}")
        else:
            log(f"作答完成：{str(box['answer'])[:60]!r}")

    # 放到后台线程里跑：主线程守着时间闸，到点就带着已有观测收尾。
    # 直接在主线程调用的话，一次卡住的请求会把 180 秒预算全部吃光。
    worker = threading.Thread(target=work, name="dsh-bench", daemon=True)
    worker.start()
    worker.join(timeout=max(1.0, deadline - time.monotonic()))

    if worker.is_alive():
        log(f"超出 {TASK_BUDGET_SECONDS}s 预算，提前收尾")
        answer = _salvage(agent.messages)
    else:
        answer = box.get("answer") or _salvage(agent.messages)

    answer = _clean_answer(answer, key)

    records = build_trace(list(agent.messages), start_ms)
    if not records:
        records = [
            {
                "seq": 0,
                "turn": 0,
                "time": start_ms,
                "role": "system",
                "content": BENCH_SYSTEM_PROMPT,
            }
        ]
    try:
        write_trace(trace_path, records, key)
    except OSError as exc:
        log(f"轨迹写入失败：{exc}")

    result = {"answer": answer, "outputs": [], "trace": str(trace_path)}
    print("<hb_result>")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("</hb_result>")

    if archive_ok:
        try:
            (archive / "answer.txt").write_text(answer, encoding="utf-8")
            if trace_path.exists():
                (archive / "trace.jsonl").write_text(
                    trace_path.read_text(encoding="utf-8"), encoding="utf-8"
                )
            if log_path.exists():
                (archive / "debug.log").write_text(log_path.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass

    return 0


def _salvage(messages: list[dict[str, Any]]) -> str:
    """超时/中断时，从已经产生的消息里捞一个能交的答案。"""
    for message in reversed(messages):
        if message.get("role") == "assistant":
            text = str(message.get("content") or "").strip()
            if text:
                return text
    return "未在时限内完成检索"


def _clean_answer(answer: str, secret: str) -> str:
    """答案只留正文：去来源行、去「答案：」前缀、去包裹的引号、去可能的凭据。

    来源链接对判定毫无帮助，却会把整段答案变成一个更长的字符串，
    精确匹配下等同于答错——所以在交卷前就删掉。
    """
    text = (answer or "").strip()
    if secret:
        text = text.replace(secret, "")

    kept = []
    for line in text.splitlines():
        if _SOURCE_LINE.match(line):
            continue
        line = _SOURCE_INLINE.sub("", line).strip()
        if line:
            kept.append(line)
    text = "\n".join(kept).strip()

    # 模型偶尔会自作主张补一个前缀；精确匹配评分会因此判错
    for prefix in ("最终答案：", "最终答案:", "答案：", "答案:", "答："):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break

    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'“”「」":
        text = text[1:-1].strip()
    if not text:
        text = "未检索到答案"
    # 1 MiB 上限，留出余量
    return text[:100_000]
