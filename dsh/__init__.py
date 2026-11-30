"""dsh —— 最小形态命令行 Agent。

dsh = DeepSeek Shell：一个跑在终端里的 ReAct 风格 agent，
只带两个爬虫工具（web_search / web_fetch），用来看清
「模型 → 工具 → 观测 → 模型」这条闭环到底是怎么转的。
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
