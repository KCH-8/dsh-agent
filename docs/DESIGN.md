# dsh 设计文档

> 面向审查者的技术说明：协议、时序、失败模式、参数选择依据。
> 代码约 1.9k 行（含测试 3.0k），全部逻辑可在半小时内读完。

---

## 1. 目标与非目标

**目标**

1. 用最少的代码展示一个 Agent 的完整闭环：模型决策 → 本地执行 → 观测回填 → 再决策。
2. 两个工具都**自己实现**（不用搜索 SDK、不用正文抽取库），把爬虫基本功暴露在代码里：请求、编码、DOM 解析、链接清洗、限速、重试、截断。
3. 没有 API Key、没有外网模型也能演示（`--mock`），保证答辩现场不因欠费/断网挂掉。
4. 可测试：所有解析逻辑是纯函数，测试不联网。

**非目标**

- 不做通用 Agent 框架：没有插件热加载、没有多 agent 编排、没有长期记忆。
- 不做大规模采集：单轮最多 8 次工具调用，单域名 ≥1s 间隔，单页 ≤3MB。
- 不处理登录态、验证码、JS 渲染、PDF/OCR。

---

## 2. 模块与依赖方向

```
            ┌──────────────┐
            │  cli.py      │  argparse / REPL / 斜杠命令 / 中断回滚
            └──────┬───────┘
                   │ 构造
            ┌──────▼───────┐        emit(event)        ┌──────────────┐
            │  agent.py    │ ────────────────────────► │  console.py  │ rich 渲染
            │  run_turn()  │                           └──────────────┘
            └──┬────────┬──┘
       chat()  │        │  run(name, args)
        ┌──────▼──┐  ┌──▼─────────────┐
        │ llm.py  │  │ tools/         │
        │Provider │  │ ToolRegistry   │
        └────┬────┘  └──┬───────┬─────┘
             │          │       │
      ┌──────▼─────┐ ┌──▼────┐ ┌▼──────────┐
      │ DeepSeek   │ │web_   │ │web_fetch  │
      │ Mock       │ │search │ │           │
      └────────────┘ └───┬───┘ └─────┬─────┘
                         └────┬──────┘
                        ┌─────▼─────┐
                        │  net.py   │ 会话 / UA / 限速 / 重试 / 解码
                        └───────────┘
```

依赖只向下：`agent` 不 import 任何具体工具，`tools` 不 import `agent`，`console` 只消费事件字典。
因此替换 UI（Web/IM）或替换模型都不需要改核心。

---

## 3. 数据协议

### 3.1 消息（OpenAI 兼容）

```
{"role": "system",    "content": str}
{"role": "user",      "content": str}
{"role": "assistant", "content": str, "tool_calls": [{"id", "type": "function",
                                                     "function": {"name", "arguments"}}]}
{"role": "tool",      "tool_call_id": str, "name": str, "content": str}
```

约束：

- `arguments` 必须是 JSON **字符串**（即使模型传了 dict，也重新序列化后再存）。
- `tool` 消息必须能对应到前一条 assistant 的 `tool_call.id`，否则 API 400。中断回滚就是为守住这条不变式。
- `reasoning_content`（deepseek-reasoner 会返回）只读不写回，避免下一轮被拒。

### 3.2 工具描述（function calling schema）

由 `Tool.schema()` 生成，`parameters` 是标准 JSON Schema。模型看不到 Python 签名，
所以 `description` 就是文档：写清「什么时候用、参数含义、结果形态、单位与上限」。

### 3.3 事件（agent → UI）

| type | 触发时机 | 主要字段 |
| --- | --- | --- |
| `thinking` | 每次请求模型前后 | `phase=start/end`, `step`, `limit`（步数上限，UI 用来显示 `2/8`） |
| `tool_call` | 决定调用某工具 | `name`, `args`, `step` |
| `tool_result` | 工具返回 | `name`, `ok`, `content`, `meta` |
| `tool_blocked` | 重复调用被拦 | `name`, `args` |
| `assistant_note` | 模型「边说边调」 | `text` |
| `step_limit` | 步数用尽 | `limit` |
| `compacted` | 上下文裁剪 | `dropped` |
| `final` | 本轮回答 | `text`, `steps`, `turn_usage`（本轮 prompt/completion/total 增量，mock 后端为空） |
| `reset` | `/reset` | — |

UI 订阅这个流即可，不需要理解 agent 内部状态。

---

## 4. 主循环

```text
run_turn(user_text):
    messages += user
    for step in 1..max_steps:
        emit thinking(start)
        turn = provider.chat(messages, tools)
        emit thinking(end)

        if not turn.tool_calls:                  # 终止条件：模型不再要工具
            messages += assistant(turn.content)
            return turn.content

        messages += assistant(turn.content, turn.tool_calls)
        for call in turn.tool_calls:
            if signature(call) 已出现 > 2 次:      # 防死循环
                messages += tool("结果不会变，请换策略")
                continue
            result = registry.run(call.name, call.arguments)   # 永不抛异常
            messages += tool(clip(result.content, 12000))

    # 兜底：不带 tools 再问一次，强制基于已有观测作答
    messages += user("（系统提示：工具额度已用完，请直接作答）")
    turn = provider.chat(messages, tools=None)
    return turn.content
```

终止条件只有一个：模型不再请求工具。步数上限不是终止条件，而是**降级**条件——
先把额度用尽的信号告诉模型，再拿一次纯文本回答，比直接中断体验好得多。

---

## 5. 失败模式与处理

| 场景 | 现象 | 处理位置 | 策略 |
| --- | --- | --- | --- |
| Key 未配置 | 启动即失败 | `cli.main` | 打印配置指引并退出码 2，提示 `--mock` |
| 401 / 402 | 鉴权失败 / 余额不足 | `llm.DeepSeekProvider` | 直接抛 `LLMError`，中文说明，不重试 |
| 429 / 5xx | 限流 / 服务端错误 | 同上 | 指数退避重试 3 次，仍失败则提示换模型 |
| 网络异常 | ProxyError / Timeout | 同上 | 重试 3 次；仍失败给出「网络异常 + 是否需代理」的可读原因 |
| 模型乱传参 | `arguments` 不是 JSON | `llm._loads_arguments` | 不丢弃，改成 `__parse_error__` 回灌，让模型自我修正 |
| 工具参数缺失 | 必填项没有 | `Tool._coerce` | 回灌「缺少必填参数 [x]」 |
| 工具执行异常 | 任意异常 | `Tool.run` | 捕获 → `ToolResult(ok=False)`，循环继续 |
| 工具名不存在 | 模型幻觉 | `ToolRegistry.run` | 回灌可用工具列表 |
| 目标站点 403 | 拒绝访问 | `net.http_get` | 可读中文原因，让模型换来源而不是重试 |
| 触发人机验证 | 页面含「安全验证」 | `web_search._looks_blocked` | 该通道视为失败，自动降级下一通道 |
| 页面无正文 | SPA / 图片页 | `web_fetch.fetch` | 明确报「可能是纯前端渲染」，而不是返回空串 |
| 步数用尽 | 循环跑满 | `agent.run_turn` | 见上节兜底 |
| 用户 Ctrl+C | 中途打断 | `cli._repl` | `rollback_last_turn()` 删掉残缺的 tool_calls |

设计原则：**对外只抛两种异常** —— 配置错误（启动期）和模型调用失败（LLMError）。
工具层的所有失败都是"数据"，必须回到 messages 里让模型看见。

---

## 6. 上下文管理

- 单条工具观测上限 12000 字符（`MAX_TOOL_CONTENT`），超出截断并标注原始长度。
- 历史总量软上限 100000 字符（`HISTORY_CHAR_BUDGET`），超出后从最早的对话开始删。
- 裁剪必须在 `user` 边界切分：`del messages[1:cut]`，保证删掉的正好是完整的「user → assistant(+tool_calls) → tool → …」序列。
- 不做摘要压缩：最小形态下，多一层 LLM 调用会让成本和延迟都不可控，也污染"观测即事实"的简单模型。

---

## 7. 抓取策略

### 7.1 请求

| 参数 | 取值 | 依据 |
| --- | --- | --- |
| 连接/读取超时 | `(10, max(30, timeout*4))` 秒 | 模型侧读超时远大于普通抓取，因为生成可能很慢 |
| 抓取超时 | 默认 20s（`DSH_TIMEOUT`） | 超过 20s 的页面通常也不适合塞进上下文 |
| 同域最小间隔 | 1.0s | 礼貌抓取；也降低触发风控概率 |
| 重试 | 3 次，退避 1.2×2^n + 抖动 | 覆盖 429/5xx/超时，不做无限重试 |
| UA | 4 条常见桌面 UA 轮换 | 单一 UA 更容易被整页判定为爬虫 |
| 单页字节上限 | 3MB | 新闻/文档页正文一般在 50–500KB，3MB 足够且防大文件 |

### 7.2 编码

`响应头 charset` → `UTF-8(strict)` → `GB18030(strict)` → `UTF-8(replace)`。
严格模式逐级尝试，避免"用 GB18030 硬解 UTF-8"造成的静默乱码。

### 7.3 正文抽取

1. 删除整块噪音标签（12 类）与噪音类名（20+ 选择器）。
2. 语义删除小体积噪音块：class/id 分词后命中 `share|recommend|qrcode|ad|nav|…`，且文本 <300 字符、或 <120 字符且含 `<p>`。
3. 选根节点：`article` / `main` 优先；否则对 `div/section` 打分
   `score = Σlen(<p> 文本) − 0.6 × Σlen(<a> 文本)`，取最高；分数 <300 视为整页都是碎片，退回 `body`。
4. 递归转 Markdown 风格文本：`h1–h6 → #`、`li → -`、`tr → a | b`、`pre → 围栏`、`a → [text](abs_url)`（仅当锚文本 <80 字，避免一堆"点击这里"）。
5. 压缩空白 → 段落边界截断 → 追加截断标记。

为什么用「段落文字 − 链接文字」而不是纯文本长度：导航区和页脚几乎全是链接，
减去链接权重后正文块的相对优势非常明显，这是 Readability 一类算法的简化版。

### 7.4 安全

- 仅允许 `http/https`。
- `socket.getaddrinfo` 解析后逐 IP 校验：private / loopback / link-local / reserved / multicast / unspecified 全部拒绝。
  （DNS rebinding 的完整防护需要在连接层固定 IP，本项目只做到解析期校验，属已知边界。）
- 不发送 Cookie、不携带用户凭据。

---

## 8. 测试策略

| 文件 | 覆盖内容 | 用例数 |
| --- | --- | --- |
| `test_web_search.py` | 四通道解析、uddg 还原、跟踪参数剥离、广告过滤、去重、验证页识别、来源站点标注 | 11 |
| `test_web_fetch.py` | 正文抽取与噪音清除、相对链接补全、内网地址拒绝、段落边界截断、跳转壳页识别与跟随 | 17 |
| `test_tools_base.py` | schema 形状、必填缺失、未知工具、字符串数字转型、异常封装、重名 | 7 |
| `test_agent.py` | 循环与消息序列、步数上限、重复拦截、错误回灌、中断回滚、reset、事件携带 limit / 本轮 token 增量 | 8 |
| `test_console.py` | 窄终端（60 列）下任何一行都不超过宽度、步骤框与耗时取舍、失败原因回显、本轮小结、横幅降级、进度条 | 10 |
| `test_harness.py` | 平台参数解析、轨迹 seq/turn/字段白名单、step_limit 记成 context、模型名发现、附件转多模态、读图失败回退 | 22 |
| `test_llm.py` | tool_calls 解析、畸形参数兜底、reasoning 隔离、URL 拼接、Key 脱敏 | 8 |
| **合计** | 全部离线，不联网不花 token | **83** |

不 mock 网络的部分：`search()` 的通道降级逻辑只测参数校验与错误分支，真实抓取靠手工实测（见下节）。

---

## 9. 渲染层

`console.py` 是唯一碰终端的文件，输入是事件字典，输出是屏幕字符。三条硬约束：

1. **宽度安全**：所有可能变长的内容（URL、query、报错原因）都先构造 `Text` 再 `truncate`，
   按 rich 的 cell 宽度计算——中文占 2 列，用 `len()` 截断会把右边顶出屏幕。
   `tests/test_console.py` 用 60 列的控制台把整套事件跑一遍，断言每一行 `cell_len ≤ 60`。
2. **信息密度**：每步给出「工具名 + 参数 + 结果规模 + 耗时」。这三个数决定下一步该不该换策略；
   失败时**无条件**展开前 6 行原因，不需要用户加 `--verbose`。
3. **可替换**：渲染层只读事件字典，绝不反向调用 agent。换成 Web UI 时新增一个 sink，
   `agent.py` 一行不改。

事件到视觉的映射：

| 事件 | 视觉 |
| --- | --- |
| `thinking(start)` | TTY 下显示转圈 `思考中 · 第 2/8 步`；非 TTY（管道/日志）不输出，避免控制字符污染 |
| `tool_call` | 打开 `╭ 步骤 n` 框，`▸ 工具名` + 参数行 |
| `tool_result` | `✓ / ✗` + 结果规模 + 引擎 + 工具耗时；失败时展开原因预览 |
| `tool_blocked` / `step_limit` / `compacted` | 统一用 `▲` 警告，说明触发了哪条兜底 |
| `final` | `回答 ───` 分隔线 + Markdown + 本轮小结（步数 / 工具次数 / 耗时 / token） |

两个数据从哪来：

- **耗时**由渲染层自己用 `perf_counter()` 量（提问→首步、单次工具、整轮），agent 不掺和，
  换 UI 时各自的计时口径互不影响。
- **本轮 token** 只能由 agent 提供：它在 `final` 事件里带 `turn_usage`（累计量之差），
  因为只有它知道每次 `chat()` 的 usage。mock 后端没有 usage，小结里就不显示，
  而不是显示一个没有意义的 `0 tokens`。

排版上刻意只画**左边框**：整框在 80 列终端会被长 URL 撑断，左边框 + 缩进既能表达层级，
又不随内容宽度抖动。参数按「`url` / `query` 优先，其余按字母序」排序，否则模型每次返回的
JSON 键序不同，同一个工具的输出会忽上忽下，截图前后对不齐。

---

## 10. 实测记录

环境：Windows 11 / Python 3.13 / 家用宽带直连（无代理，无 Cookie），2026-11-30。
补充实测（2026-12-10，评测机房网络）：同一份代码在机房 IP 上，搜狗 / 360 / 百度全部返回
「人机验证」，Bing 对三个不同查询返回同一批站点首页，DuckDuckGo 直连超时（重试 3 次烧掉 50 秒）。
头条搜索（`so.toutiao.com`）在两种网络下都能 1 秒内返回服务端渲染的结果与摘要，因此被提到第一通道。

| 通道 | HTTP | 页面大小 | 解析结果 | 结论 |
| --- | --- | --- | --- | --- |
| 头条搜索 | 200 | ~1.8MB | 每卡一条，标题与摘要同卡 | 机房 IP 下唯一稳定可用的中文通道，默认首选 |
| 搜狗 | 200 | ~520KB | 3/3 命中结构 | 住宅网络可用，机房 IP 触发验证码 |
| 360 | 200 | ~480KB | 3/3 命中结构 | 可用，部分结果为 `/link?m=` 跳转 |
| Bing（cn 重定向） | 200 | ~104KB | 10 个 `li.b_algo`，但只按首个关键词召回 | 英文兜底，实际经常返回泛结果 |
| DuckDuckGo HTML | ProxyError / 超时 | — | — | 国内直连不可用 |
| 百度 | 200 → 200 | 1.25MB → 2.6KB | 首次 106 个 `c-container`，第二次命中「百度安全验证」 | 不可靠，未采用 |

同一次实测里 `web_fetch` 的表现：

- 网易号文章 1055 字符，正文完整，分享条/二维码块被清除；
- 菜鸟教程 1151 字符，标题层级与代码块保留，相对链接被补成绝对地址。

### 10.1 搜狗结果链接是「跳转壳页」（实测踩到的坑）

第一次用 mock 模式跑完整链路时，`web_fetch` 对搜狗的第一条结果直接报「没抽到正文」。抓下来看，

```
GET https://www.sogou.com/link?url=hedJjaC291OB0PrGj...
→ 200, 260 字节

<meta content="always" name="referrer">
<script>window.location.replace("https://blog.csdn.net/.../160721439")</script>
<noscript><META http-equiv="refresh" content="0;URL='https://blog.csdn.net/...'"></noscript>
```

原因不是反爬，而是**服务端返回的是一个只含 JS 跳转的壳页**：`requests` 不会执行 JS，`allow_redirects=True` 也拿不到它（这是 200 而不是 3xx）。壳页里的 `url` 参数是加密串，解不出明文，只能跟跳。

修复要点（`web_fetch._redirect_target`）：

1. 判定条件必须**同时**满足「HTML < 4KB」和「去标签后的可见文字 < 80 字符」，否则正常首页里的一行 `location.href` 也会被误判；
2. 依次尝试 `location.replace/href/assign` 与 `<meta http-equiv="refresh">`，后者属性顺序不固定，所以整标签取出再找 `url=`；
3. 最多跟 2 跳，成环时明确报「连续跳转超过 2 次」；
4. **每一跳都重新做 `_assert_public_url` 与 robots 检查** —— 否则攻击者可以用一个公网跳转页把请求引到内网，绕过 SSRF 防护。

修复后同一条链路：搜狗壳页 → `blog.csdn.net/.../160721439`，抓到 26552 字符正文，正常截断。

顺带暴露的第二个问题：搜狗结果里的 URL 长时间是 `/link?url=...`，模型看不出这是哪个站。现在解析器会从 `cite` 里抽站点名（搜狗新版卡片能给全，老版把域名也省略成 `https://www.zhengrua...`），抽不到时就在结果里标一行「这是搜索站的跳转链，web_fetch 会自动跟随」——把限制说清楚，比让模型猜要好。

---

## 11. 演进方向（按性价比排序）

1. **流式输出**：`stream=true` 解析 SSE，逐 token 上屏；`Agent` 只需把 `chat` 换成生成器。
2. **工具并行**：同一 assistant 消息里的多个 tool_calls 用线程池执行，注意同域限速要串行化。
3. **正文抽取升级**：接入 `readability-lxml` 作为对照实现，用固定样本集做 A/B 评估。
4. **搜索质量评估**：构造 30 条查询的小评测集，统计各通道的「前 3 条相关率」，把第 9 节的定性结论变成数字。
5. **缓存**：URL → 抽取结果的磁盘缓存（带 TTL），省重复请求，也便于复现。
