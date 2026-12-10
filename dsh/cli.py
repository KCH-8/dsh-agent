"""命令行入口：交互式 REPL + 一次性问答。

用法：
    python -m dsh                     交互聊天
    python -m dsh "问题"               一次性问答
    python -m dsh --mock              离线演示（不调模型）
    python -m dsh --schemas           打印工具 JSON Schema
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .agent import Agent
from .config import Settings, load_env
from .console import (
    EventRenderer,
    console,
    error,
    print_banner,
    print_help,
    print_status,
    print_tool_schemas,
    print_tools,
    warn,
)
from .llm import LLMError, build_provider
from .tools import build_registry

EXAMPLES = """示例：
  python -m dsh                          # 进入交互模式
  python -m dsh "最近有什么值得关注的开源爬虫框架"   # 一次性问答
  python -m dsh --mock                   # 没有 API Key 也能跑通工具闭环
  python -m dsh --schemas > tools.json   # 导出工具 schema 给报告用
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dsh",
        description="dsh (DeepSeek Shell) —— 最小形态命令行 Agent，带 web_search / web_fetch 两个爬虫工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    parser.add_argument("prompt", nargs="*", help="一次性提问；留空则进入交互模式")
    parser.add_argument("--mock", action="store_true", help="离线演示模式：不调用真实模型，用固定策略驱动工具")
    parser.add_argument("--model", help="覆盖 DSH_MODEL，例如 deepseek-chat / deepseek-reasoner")
    parser.add_argument("--max-steps", type=int, help="单轮最多允许几次工具调用，默认取 DSH_MAX_STEPS")
    parser.add_argument("--verbose", "-v", action="store_true", help="打印工具返回内容的前几行")
    parser.add_argument("--schemas", action="store_true", help="打印工具 JSON Schema 后退出")
    parser.add_argument("--version", action="version", version=f"dsh {__version__}")
    return parser


def _load_settings(args: argparse.Namespace) -> Settings:
    # 先找当前目录的 .env，再退回仓库根目录的 .env（方便在任意子目录下启动）
    load_env()
    load_env(Path(__file__).resolve().parents[1] / ".env")

    settings = Settings.from_env(mock=args.mock)
    if args.model:
        settings = replace(settings, model=args.model)
    if args.max_steps:
        settings = replace(settings, max_steps=max(1, args.max_steps))
    return settings


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # 评测平台（Harness Bench）的调用格式：dsh --baseurl ... --key ... prompt "..."
    # 参数名与交互模式完全不同，先分流，避免 argparse 报「无法识别」
    if any(token in ("--baseurl", "--key") for token in argv):
        from .harness import run as run_harness

        return run_harness(argv)

    args = build_parser().parse_args(argv)
    settings = _load_settings(args)

    registry = build_registry(settings)

    if args.schemas:
        print_tool_schemas(registry)
        return 0

    if not settings.mock and not settings.has_api_key:
        error(
            "没有找到 API Key。\n\n"
            "  1) cp .env.example .env，填入 DSH_API_KEY=sk-...\n"
            "  2) 或者直接跑离线演示：python -m dsh --mock\n\n"
            "DeepSeek 控制台：https://platform.deepseek.com/api_keys",
            title="缺少配置",
        )
        return 2

    provider = build_provider(settings)
    renderer = EventRenderer(verbose=args.verbose)
    agent = Agent(settings, provider=provider, registry=registry, emit=renderer)

    print_banner(settings, getattr(provider, "name", "unknown"), registry.names())

    prompt = " ".join(args.prompt).strip()
    if prompt:
        return _run_once(agent, prompt)
    return _repl(agent)


def _run_once(agent: Agent, prompt: str) -> int:
    try:
        agent.run_turn(prompt)
        return 0
    except KeyboardInterrupt:
        console.print()
        warn("已中断。")
        return 130
    except LLMError as exc:
        error(str(exc), title="模型调用失败")
        return 1
    except Exception as exc:  # noqa: BLE001
        error(f"{exc.__class__.__name__}: {exc}")
        return 1


def _repl(agent: Agent) -> int:
    while True:
        try:
            raw = console.input("[bold cyan]你 › [/bold cyan]").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            console.print("再见。", style="dsh.dim")
            return 0

        if not raw:
            continue

        if raw.startswith("/"):
            if _handle_command(raw, agent):
                return 0
            continue

        try:
            agent.run_turn(raw)
        except KeyboardInterrupt:
            # 中断后必须回滚历史，否则残留的 tool_calls 会让下一轮请求 400
            agent.rollback_last_turn()
            console.print()
            warn("已中断本轮，上下文已回滚到提问前。")
        except LLMError as exc:
            agent.rollback_last_turn()
            error(str(exc), title="模型调用失败")
        except Exception as exc:  # noqa: BLE001
            agent.rollback_last_turn()
            error(f"{exc.__class__.__name__}: {exc}")


def _handle_command(raw: str, agent: Agent) -> bool:
    """处理 / 命令。返回 True 表示要退出。"""
    command = raw.split()[0].lower()

    if command in ("/exit", "/quit", "/q"):
        console.print("再见。", style="dsh.dim")
        return True
    if command == "/help":
        print_help()
    elif command == "/tools":
        print_tools(agent.registry)
    elif command == "/schemas":
        print_tool_schemas(agent.registry)
    elif command == "/status":
        print_status(agent.status())
    elif command == "/reset":
        agent.reset()
        console.print("已清空上下文，可以开始新话题。", style="dsh.dim")
    elif command == "/model":
        status = agent.status()
        console.print(f"后端 {status['provider']}　模型 {status['model']}", style="dsh.dim")
    else:
        warn(f"未知命令 {command}，输入 /help 查看可用命令。")
    return False


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
