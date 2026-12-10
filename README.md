# dsh · DeepSeek Shell

> 一个跑在命令行里的**最小形态 Agent**：单进程、单循环、两个爬虫工具。
> 用来看清「模型 → 调工具 → 读观测 → 再决定」这条闭环到底是怎么转起来的。

[![tests](https://img.shields.io/badge/tests-83%20passed-brightgreen)](https://github.com/KCH-8/dsh-agent/actions/workflows/ci.yml) [![python](https://img.shields.io/badge/python-3.10%2B-blue)]() [![license](https://img.shields.io/badge/license-MIT-green)]()

仓库：<https://github.com/KCH-8/dsh-agent>

`dsh` 不带框架、不带插件系统、不带记忆库。全部逻辑就是 `dsh/agent.py` 里的一个 `for` 循环，
配两个手写的爬虫工具：`web_search`（自己抓搜索结果页解析）和 `web_fetch`（抓正文并清洗）。

```
你 › 2026 年数据爬虫要注意哪些合规问题？

  → web_search(query=2026 数据爬虫 合规 法律边界, max_results=5)
  ← ok · 引擎 sogou · 5 条结果
  → web_fetch(url=https://..., max_chars=6000)
  ← ok · 4318 字符

  先给结论：抓公开数据本身不违法，风险主要来自「抓什么、怎么抓、抓完怎么用」...
  [1] ...  https://...
```

---

## 目录

- [功能](#功能)
- [快速开始](#快速开始)
- [三种用法](#三种用法)
- [终端长什么样](#终端长什么样)
- [在 VS Code 里跑](#在-vs-code-里跑)
- [接入评测平台（Harness Bench）](#接入评测平台harness-bench)
- [项目结构](#项目结构)
- [它是怎么跑起来的](#它是怎么跑起来的)
- [两个工具的实现要点](#两个工具的实现要点)
- [实测：搜索引擎通道怎么选](#实测搜索引擎通道怎么选)
- [测试](#测试)
- [设计取舍与已知限制](#设计取舍与已知限制)
- [合规说明](#合规说明)
- [审查索引（对照评分点）](#审查索引对照评分点)

---

## 功能

| 能力 | 说明 |
| --- | --- |
| 命令行聊天 | `python -m dsh` 进入 REPL，支持多轮上下文、`/` 命令、Ctrl+C 安全中断 |
| 工具调用闭环 | 模型自主决定搜什么、抓哪个页面，最多 8 步（可配），到顶强制收尾 |
| `web_search` | 自写解析器抓 搜狗 / 360 / Bing / DuckDuckGo 结果页，四通道自动降级，**无需任何 API Key** |
| `web_fetch` | 抓单页并抽正文：去导航/广告/脚本，保留标题层级、列表、表格、代码块；SSRF 防护 + 字节/字符双截断 |
| 离线演示 | `--mock` 用固定策略驱动工具，没有 Key、没有网络模型也能完整演示链路 |
| 可切换后端 | 任何 OpenAI 兼容端点（DeepSeek 官方 / 通义 / 自建网关），改 `.env` 三行即可 |
| 可观测 | 每一步工具调用、参数、返回大小、耗时都以事件形式打到终端，方便截图写报告 |
| 可视化终端 | 步骤缩进框 + 状态图标 + 实时计时 + 本轮 token 小结；`/status` 有上下文占用进度条 |

---

## 快速开始

要求：Python 3.10+（开发环境 3.13），能访问外网。

```bash
git clone https://github.com/KCH-8/dsh-agent.git && cd dsh-agent

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env      # 填入 DSH_API_KEY=sk-...
python -m dsh
```

> 国内网络提示：`https://` 打不开时改用 SSH，两条通道互为备份，哪条通就走哪条——
> `git clone git@github.com:KCH-8/dsh-agent.git`（22 端口）
> `git clone ssh://git@ssh.github.com:443/KCH-8/dsh-agent.git`（HTTPS 被墙但 22 也被封时用）
> 本机实测：443 会被间歇性 reset，22 更稳；推送失败就换一条重试，不必改配置。

`.env` 关键项（全部可选，除 Key 外都有默认值）：

```ini
DSH_API_KEY=sk-xxxxxxxx          # 必填，DeepSeek 控制台申请
DSH_BASE_URL=https://api.deepseek.com/v1
DSH_MODEL=deepseek-chat
DSH_MAX_STEPS=8                  # 单轮最多几次工具调用
DSH_TIMEOUT=20
DSH_RESPECT_ROBOTS=false         # 置 true 则抓取前检查 robots.txt
```

不想申请 Key？直接跑离线演示：

```bash
python -m dsh --mock
```

`--mock` 只替换**模型**：它会按固定规则决定调哪个工具，工具本身仍然真实联网抓取。
所以它既能证明「循环 + 工具 + 观测回填」是通的，又不花一分钱。

---

## 三种用法

```bash
# 1. 交互式（推荐，答辩演示用这个）
python -m dsh

# 2. 一次性问答
python -m dsh "DeepSeek V4 有几个版本，上下文多长"

# 3. 离线演示（无 Key）
python -m dsh --mock "爬虫怎么控制请求频率"
```

交互模式下的命令：

| 命令 | 作用 |
| --- | --- |
| `/help` | 命令列表 |
| `/tools` | 列出工具及参数说明 |
| `/schemas` | 打印工具的原始 JSON Schema（写报告可直接截图） |
| `/status` | 当前后端、模型、轮数、上下文字符数、累计 token |
| `/reset` | 清空上下文，开新话题 |
| `/model` | 查看当前后端与模型 |
| `/exit` | 退出（Ctrl+D 同效） |

其他参数：`--model`、`--max-steps`、`--verbose`（打印工具返回预览）、`--schemas`、`--version`。

---

## 终端长什么样

一次带工具调用的完整对话（下面是真实输出，只是把 URL 截短了）：

```
┌─────────────── dsh · DeepSeek Shell  v0.1.0 ────────────────┐
│  ██████╗  ███████╗ ██╗  ██╗                                 │
│  ██╔══██╗ ██╔════╝ ██║  ██║   后端  deepseek                │
│  ██║  ██║ ███████╗ ███████║   模型  deepseek-chat           │
│  ██║  ██║ ╚════██║ ██╔══██║   Key   sk-bd0...44c5           │
│  ██████╔╝ ███████║ ██║  ██║   工具  web_search · web_fetch  │
│  ╚═════╝  ╚══════╝ ╚═╝  ╚═╝                                 │
└─────────────────────────────────────────────────────────────┘
你 › BeautifulSoup 怎么选中 class 含 foo 的 div
  ╭ 步骤 1
  │ ▸ web_search
  │   query="BeautifulSoup 怎么选中 class 含 foo 的 div"
  │   max_results="5"
  │ ✓ 5 条结果 · 引擎 sogou · 870ms
  ╰
  ╭ 步骤 2
  │ ▸ web_fetch
  │   url="https://www.sogou.com/link?url=hedJjaC291OB0PrGj_c3…"
  │   max_chars="4000"
  │ ✓ 13,602 字符 · 已截断 · 3.4s
  ╰ 本步 4.1s

回答 ────────────────────────────────────────────────────────────
（模型的 Markdown 回答，标题、列表、代码块都保留）

  2 步 · 2 次工具 · 5.4s · 1,204 tokens
```

几个刻意的设计：

- **只画左边框**。整框在 80 列终端里会被长 URL 撑断，左边框 + 缩进既能表示层级，又不会随着内容宽度变化。
- **按显示宽度截断，不是按字符数**。中文在终端里占 2 列，用 `len()` 截断会把右边顶出屏幕；渲染层统一走 `Text.truncate`（rich 的 cell 宽度计算），并有单测把「任何一行都不超过终端宽度」钉死。
- **`✓` / `✗` 与耗时**。抓取失败（521、超时、没抽到正文）在这里一眼能看出来，配合 `--verbose` 还能展开返回内容的前几行。
- **`╰` 行只在有信息时写**。一步只调一次工具且模型几乎没思考时，本步耗时等于工具耗时，重复一遍是噪音，直接留空；一旦思考超过 0.5 秒或一步调了多个工具，才补 `本步 4.1s（含模型思考 1.2s）`。
- **回答末尾一行小结**：几步、几次工具、总耗时、本轮 token。写报告时可以直接引用「这一问答花了 5.4 秒、1204 tokens」。
- **`/status` 的进度条**：上下文占用 `█████░░░░░ 42,000 / 100,000 字符 42%`，接近 85% 会变黄、变红，提示该 `/reset` 了。
- **窄终端自动降级**：宽度小于 72 列时，横幅的 logo 和参数从并排改成上下排列。

---

## 在 VS Code 里跑

仓库自带 `.vscode/` 配置，clone 下来就能用，不用手动配解释器、不用手动 activate：

```bash
code dsh-agent        # 或在 VS Code 里「打开文件夹」
```

打开后会发生三件事：

1. **终端自动启动**，面板里已经在跑 `run.cmd`，光标停在 `你 ›` 上，直接输入问题即可（如「Python 的 requests 库最新版本是多少」）。它会先看 `.env`：填了 `DSH_API_KEY` 就连 DeepSeek 正常问答，没填就自动降级成 mock（不调模型，但 `web_search` / `web_fetch` 仍然**真实联网抓取**）。
2. 左下角解释器已指向 `.venv`，终端环境设了 `PYTHONUTF8=1`，Windows 下不会出现 rich 画框错位或中文乱码。
3. 想跑别的模式：`Ctrl+Shift+P` → `Tasks: Run Task`，可选

| 任务 | 作用 |
| --- | --- |
| `dsh: 交互模式（自动判断后端）` | 有 Key 连模型，没 Key 走 mock；打开文件夹时自动运行 |
| `dsh: 交互模式（真实模型）` | 强制读 `.env` 里的 `DSH_API_KEY`，调用 DeepSeek |
| `dsh: 交互模式（离线 mock，不花 token）` | 强制离线，适合反复演示工具链路 |
| `dsh: 跑测试` | `pytest -v`（`Ctrl+Shift+B` 也可） |
| `dsh: 打印工具 Schema` | 导出工具定义，写报告用 |

按 `F5` 可直接调试：`launch.json` 里预置了「交互模式（mock）」和「一次性问答（mock）」，可以在 `agent.run_turn` 或工具函数里打断点，看消息是怎么一条条追加进去的。

> 如果终端没自动起来，多半是 VS Code 首次打开时把自动任务请求拦了——允许一次即可；也可以手动执行 `.\.venv\Scripts\python.exe -m dsh --mock`。

Windows 上还有个更省事的入口：双击仓库根目录的 **`run.cmd`**。它会自动判断——`.env` 里有 `DSH_API_KEY` 就连真实模型，没有就进 mock 模式，省得记命令。

---

## 接入评测平台（Harness Bench）

`dsh` 可以直接作为评测平台的 Agent 参赛。平台不读 `.env`、不进 REPL，而是**每题启动一次进程**，把模型地址和临时凭据用参数传进来：

```bash
dsh --baseurl <模型地址> --key <临时凭据> prompt "<完整提示词>"
```

识别这三个参数后走 `dsh/harness.py`，而不是交互入口。差别只有三点：配置全来自命令行、只跑一轮、把过程写成平台能校验的 JSONL。**agent 循环本身一行没改**——这一层是纯适配器。

跑完在 `stdout` 输出（日志一律走 `stderr`）：

```
<hb_result>
{"answer": "2.34.2", "outputs": [], "trace": "/abs/path/dsh_trace.jsonl"}
</hb_result>
```

轨迹按平台规则生成，两条容易被忽略但会直接判 `output_error` 的细节：

| 规则 | 踩过的坑 |
|---|---|
| `tool` 记录只能是 `name` / `arguments` / `result` | 一开始顺手带了 `content: ""`，多一个字段就是 `output_error` |
| `turn` 从 1 开始，系统提示用 0 | 步数用尽后程序自己插入的收尾指令是 `user` 消息，会让 `turn` 跳到 2；改记成 `context`（附 `source: "step_limit"`）才不冒充用户发言 |

另外三处工程处理：模型名走 `GET /models` 自动发现（平台只给地址不给模型）；`trust_env=False` 不吃 shell 里的 `HTTP_PROXY`，保证结果可复现；150 秒软超时，快到点就不再发起新请求，宁可交一个短答案也不让整题超时。

配套 27 个离线用例（`tests/test_harness.py`）专盯这些格式约束，CI 里和其余测试一起跑。

### 实测结果（WebSearch Bench v1，7 题）

| 轮次 | 配置 | 结果 |
| --- | --- | --- |
| 1 | 4 步、150 秒预算 | 28.57%（2/7），首题卡到 180 秒被判超时 |
| 2 | 收紧读超时 + 后台线程守时间闸 | 42.86%（3/7），再没出现过 timeout |
| 3 | 5 步 + 禁止连着换关键词搜索 | 57.14%（4/7），当轮 80 人里第 53 |
| 4 | 直接传附件 URL 让模型侧读图（实验） | 28.57%，签名链接过期后 404，读图链路还拖慢一题，先回退 |
| 5 | 换头条搜索为主通道 + 工具看门狗 + 3 步内作答 | **71.43%（5/7）**，当轮第 27，总耗时 144 秒 |
| 6 | 提示词注入「今天是哪天」+ 答案禁止带网址 | 71.43%（5/7），复跑稳定 |
| 7 | 附件图下载后内联成 data URI（默认开启） | **71.43%（5/7）**，Q1 由「时对时错」变为稳定答对，总耗时 111 秒 |

第 5 轮是分水岭，三个改动各自解决一个具体问题：

- **搜索引擎换血**：评测机房的 IP 上，搜狗/360/百度全是「人机验证」，Bing 只回站点首页，DuckDuckGo 直接超时（每问白烧 50 秒）。实测头条搜索（`so.toutiao.com`）服务端直出结果与摘要，1 秒返回，换成第一通道后「搜不到」的题基本消失。
- **工具看门狗**：`DSH_TOOL_TIMEOUT=20`，单次工具调用超过 20 秒就当失败返回。requests 的 timeout 管不到 DNS 解析，之前一次卡死能吃掉整题 125 秒。
- **提示词收紧**：最多 3 次工具调用、摘要里有答案就停手、只写被问到的值、禁止「无法确定」收尾。第 6 轮再补一条「今天是 2026 年 12 月 10 日」——检索结果只写「12 月 4 日」时，模型不再把年份猜成 2025。

第 7 轮修的是「看不见附件」这个隐性坑：题面里的图片链接只有本次运行期间有效，模型服务侧再取一次经常 404（实测返回 `{"code":"missing"}`）。现在进程内先下载、base64 内联成 `data:` URI 再发，读图链路只剩「本地 → 模型」一段。附件是「任务索引卡」——图里直接写着 `NASA / MISSION INDEX / OSIRIS-REx / Sample return capsule`——看得见图，第一题就不会再在 OSIRIS-REx 与别的返回舱之间摇摆。

剩下两道题（知乎某答主的回答总数、某公司中期业绩里的上市开支）都不是「搜不到」，而是**目标数据在登录墙或 PDF 财报里**：知乎对机房 IP 直接 403，港股公告是 PDF 而本项目没有 PDF 解析依赖。这是当前工具集的能力边界，不是调用策略问题。

同一份代码连跑多轮，成绩在 **57.14%–71.43%** 之间波动（榜单取最近一轮）。原因有两个：附件图需要模型真的能读，检索每次返回的页面也不同，模型对同一事实的措辞（「2023-09-24」还是「2023年9月24日」）并不稳定；判分只看答案串，这些差异会被放大。上面两道题则稳定为 0。

---

## 项目结构

```
dsh-agent/
├── dsh/
│   ├── __main__.py        # python -m dsh 入口
│   ├── cli.py             # 参数解析、REPL、斜杠命令、中断保护
│   ├── agent.py           # ★ 核心：工具调用循环、步数上限、上下文裁剪
│   ├── llm.py             # Provider 抽象 + DeepSeekProvider + MockProvider
│   ├── config.py          # 环境变量 → 冻结的 Settings
│   ├── console.py         # 事件流 → 终端渲染（rich），换 UI 只改这里
│   └── tools/
│       ├── base.py        # Tool / ToolRegistry / ToolResult，参数校验与错误封装
│       ├── net.py         # HTTP 公共层：UA 轮换、同域限速、退避重试、编码解码
│       ├── web_search.py  # 五个搜索引擎的抓取 + 解析 + 降级 + 时间预算
│       └── web_fetch.py   # 正文抽取、噪音清理、SSRF 防护、截断
├── tests/                 # 91 个离线测试 + 6 个真实页面 fixture
├── docs/DESIGN.md         # 设计文档：协议、时序、失败策略、实测数据
└── .env.example
```

分层原则：`cli` 只管输入输出，`agent` 只管循环，`llm` 只管协议，`tools` 只管抓取与解析。
换模型不动 agent，换界面不动 agent，加工具不动 agent。

---

## 它是怎么跑起来的

全部状态就是一个 `messages` 列表，循环体不到 60 行：

```python
messages = [{"role": "system", "content": SYSTEM_PROMPT}]

while step <= max_steps:
    turn = llm.chat(messages, tools=registry.schemas())   # 1. 问模型
    if not turn.tool_calls:                               # 2. 不要工具 = 结束
        return turn.content
    messages.append(assistant_msg_with_tool_calls)        # 3. 记录模型的"决定"
    for call in turn.tool_calls:
        result = registry.run(call.name, call.arguments)  # 4. 本地执行工具
        messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                                                          # 5. 观测回填，进入下一轮
```

一轮真实对话的消息序列：

```
system      人设 + 工具使用规则
user        "帮我查一下 X"
assistant   tool_calls=[web_search("X")]      ← 模型的第一个决定
tool        "搜索：X / [1] 标题 / URL / 摘要"   ← 我们塞回去的观测
assistant   tool_calls=[web_fetch("https://...")]  ← 基于观测的第二个决定
tool        "URL / 状态 200 / 正文 4318 字符..."
assistant   "先给结论：..."                    ← 不再要工具，本轮结束
```

几个不显眼但重要的细节：

- **步数上限兜底**：循环用尽后追加一条系统提示，然后**不带 tools** 再请求一次，让模型用现有信息收尾，而不是把半截过程丢给用户。
- **重复调用拦截**：同一工具、同一参数第 3 次出现时不再执行，直接把「结果不会变，请换策略」写回观测。这是最小形态下最划算的防死循环手段。
- **上下文裁剪**：历史超过 10 万字符时，从最早的对话开始整轮丢弃，并且在 `user` 消息边界切，保证 `assistant(tool_calls)` 与 `tool` 永远成对，不会让 API 报 400。
- **中断保护**：Ctrl+C 后回滚到本轮提问前，避免残留的 tool_calls 污染下一轮。

---

## 两个工具的实现要点

### `web_search`：自己抓结果页

不调任何搜索 API，直接解析 HTML。核心难点和对应处理：

| 难点 | 处理方式 |
| --- | --- |
| 结果链接是跳转壳<br>`//duckduckgo.com/l/?uddg=<编码>` | 解析 `uddg` 参数并 `unquote` 还原真实地址；搜狗/360 的 `/link?url=` 是加密串解不出，保留原样并在结果里标注「跳转链」，由 `web_fetch` 跟随 |
| 关键词被 `<em>` 高亮切碎 | 用空格连接文本段后做定点去空格：中文之间、标点前、连字符两侧，避免「Python .org」「DeepSeek- V4」 |
| 编码混乱 | 按 响应头 charset → UTF-8 → GB18030 依次严格解码 |
| 站点反爬 | 四通道降级 + 同域 ≥1s 间隔 + UA 池轮换 + 429/5xx 指数退避 |
| 页面改版 | 每个站点一个独立解析函数，失败只降级不抛错；摘要还有「最长叶子节点」兜底 |

### `web_fetch`：抓正文而不是抓整页

- **噪音清理**：先按标签删（script/style/nav/footer/aside/header/form…），再按 class/id 语义删小体积块（`share`/`recommend`/`qrcode`/`ad` 等），并且要求「文本量小 + 无成段文字」才删，避免误伤正文。
- **跳转壳页跟随**：搜索结果的 `/link?url=hedJj...` 是**加密参数**，解不出来，服务端只回一个 260 字节的壳页：`window.location.replace("真实地址")` + `<noscript><meta refresh>`。`requests` 拿到的是这个壳，直接抽正文永远是空的。所以先判定「页面 < 4KB 且可见文字 < 80 字符」才认为是壳页，再取 JS / meta refresh 里的目标地址，最多跟 2 跳；**每一跳都重新做 IP 校验与 robots 检查**，防止被壳页带到内网。
- **正文定位**：`article` / `main` 优先，否则按「`<p>` 文字量 − 链接文字量 × 0.6」打分选最像正文的容器。
- **结构化输出**：标题转 `#`，列表转 `-`，表格转 `a | b`，代码块加围栏——比直接丢 HTML 省一半以上 token，模型也更好读。
- **SSRF 防护**：域名先解析成 IP，私有/回环/链路本地/保留地址一律拒绝（`127.0.0.1`、`10.0.0.0/8`、`localhost`、`file://`…）。
- **双截断**：单页最多读 3MB 字节，回灌模型前按字符截断，且优先在段落边界断开。

---

## 实测：搜索引擎通道怎么选

这部分是实测结论，也是本项目最值得写进报告的一节。同一台机器、无代理、无 Cookie：

| 通道 | 能否直连 | 查询是否完整生效 | 备注 |
| --- | --- | --- | --- |
| 头条搜索 `so.toutiao.com` | ✅ | ✅ 完整 | 服务端直出 HTML，摘要质量最好，机房 IP 下也稳定；本次默认首选 |
| 搜狗 `www.sogou.com/web` | ✅ | ✅ 完整 | 住宅网络相关度最好；机房 IP 上稳定返回「人机验证」 |
| 360 `www.so.com/s` | ✅ | ✅ 完整 | 结构规整（`li.res-list`），部分结果为 `/link?m=` 跳转；机房 IP 同样会被验证码拦 |
| Bing `www.bing.com/search` | ✅ | ⚠️ 只取首个关键词 | `cn.bing.com` 对无 Cookie 请求会「简化查询」：查「北京 明天 天气」返回北京百科/景点，连换三个关键词返回的结果一模一样 |
| DuckDuckGo HTML | ❌ 国内直连不通 | — | 需代理；代码保留为最后兜底，且强制 `retries=1` + 短超时，避免一题烧掉 50 秒 |
| 百度 `www.baidu.com/s` | ⚠️ 首次成功 | ✅ | 连续请求第 2 次即返回「百度安全验证」（2.6KB 验证页），因此**未纳入**通道列表 |

所以 `engine=auto` 的降级链是：**头条 → Bing → 360 → 搜狗 → DuckDuckGo → DDG Lite**。
单通道也可显式指定：`engine=toutiao / cn / sogou / 360 / bing / ddg`。

除了「选哪个站」，还有两条时间纪律，否则一次搜索能把 180 秒的题预算吃掉一半：

- 单次 `search()` 总预算 `DSH_SEARCH_BUDGET=14` 秒，到点就带着已有结果返回，不再逐个降级；
- 每个通道 `retries=1`，只在 429/5xx 时退避，连不通的站立刻放弃。

`web_search` 的返回里会带上降级记录，例如：

```
（降级记录：sogou 失败：抓取 ... 失败：网络错误：ProxyError；360 返回页面里没有解析到结果）
```

这样模型（和看日志的你）都能知道「没搜到」是关键词问题还是通道问题。

---

## 测试

```bash
pytest -q          # 91 passed
```

全部离线，不联网、不花 token：

- `test_web_search.py` —— 用 fixtures 里**从真实页面截取**的前 3 个结果块，验证三个解析器；含 uddg 还原、utm 参数剥离、广告过滤、去重、验证页识别。
- `test_web_fetch.py` —— 正文抽取（结构保留 / 噪音清除 / 相对链接补全）、内网地址拒绝、段落边界截断；**跳转壳页**的单测与端到端跟随（含每跳 SSRF 检查、环状跳转兜底）。
- `test_agent.py` —— 脚本化假模型驱动循环：工具调用→观测回填、步数上限强制收尾、重复调用拦截、工具报错回灌、中断回滚。
- `test_llm.py` —— tool_calls 解析、非法 JSON 参数兜底、`reasoning_content` 隔离、base_url 拼接。
- `test_tools_base.py` —— schema 形状、必填参数缺失、未知工具、字符串数字转型、handler 异常不外抛。

CI 见 `.github/workflows/ci.yml`（push 时自动跑 pytest）。

---

## 设计取舍与已知限制

刻意**不做**的事，以及为什么：

| 不做 | 原因 |
| --- | --- |
| 流式输出 | 最小形态下非流式更容易看清「一次完整决策」，也便于逐事件打日志；流式是纯体验优化 |
| 多工具并行调用 | 并行会打乱「看清结果再决定」的教学节奏，且搜索/抓取本身有限速要求 |
| 向量记忆 / RAG | 属于另一个课题；本项目只保留一个 `messages` 列表，上下文超限就整轮丢弃 |
| 浏览器渲染 | 不引入 Playwright，纯 HTTP + DOM；遇到纯 JS 站点会明确报「没抽到正文」而不是静默返回空 |
| PDF / OCR | 直接给出可读错误，引导换网页版，避免半成品能力 |

已知限制：

- 纯前端渲染（SPA）页面抽不到正文；`web_fetch` 会明确提示原因。
- 搜索通道依赖对方页面结构，站点改版会导致解析失效（已做降级与兜底，但不可能 100% 免疫）。
- 仓库里的 fixture 是「真实页面截取的片段」，用于锁定当前结构；结构大改时测试会先失败，这是预期行为。

---

## 合规说明

这是一个**教学项目**，抓取行为遵守以下边界：

1. 只抓**公开可访问**的页面，不处理登录态、不绕过验证码、不伪造 Cookie；
2. 同域名请求间隔 ≥ 1 秒，失败指数退避，不做高并发压站；
3. 提供 `DSH_RESPECT_ROBOTS=true` 开关，开启后抓取前检查 robots.txt；
4. 抓到的内容仅作为模型当轮的上下文，不落盘、不二次分发、不做数据集沉淀。

如果你要把它用于长期、批量采集，请自行确认目标站点的服务条款与当地法律（《网络安全法》《数据安全法》《个人信息保护法》以及 robots 协议），并优先考虑官方 API。

---

## 审查索引（对照评分点）

| 老师可能关心的点 | 看哪里 |
| --- | --- |
| Agent 循环本质 | `dsh/agent.py` → `Agent.run_turn`（含步数上限、重复拦截、上下文裁剪） |
| 工具如何注册给模型 | `dsh/tools/__init__.py` + `base.py` 的 `Tool.schema()` |
| 爬虫基本功 | `dsh/tools/web_search.py`（四通道解析）、`net.py`（重试/限速/编码） |
| 正文抽取算法 | `dsh/tools/web_fetch.py` → `html_to_text` / `_pick_content_root` |
| 安全考虑 | `web_fetch._assert_public_url`（SSRF）、`Tool._coerce`（参数校验） |
| 错误处理 | 工具异常一律转成文本观测，不炸循环；模型 API 错误分级提示（401/402/429/5xx） |
| 可测试性 | `tests/`，91 个离线用例；`llm.Provider` 协议让模型可被脚本替换 |
| 实测数据 | 本文「实测：搜索引擎通道怎么选」+ `docs/DESIGN.md` |

更细的协议与时序说明见 [`docs/DESIGN.md`](docs/DESIGN.md)。

---

MIT License · 仅用于课程学习与个人研究
