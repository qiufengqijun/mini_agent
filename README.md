> 本项目为作者独立作品，未授权小红书「代码熊」团队及其成员（含「古希腊掌管代码的神」）使用；上述主体不得复制、转售、以本项目名义收费，或将其用于任何商业用途。

# mini_agent

一个单进程的个人 agent：一个 Python 包，模型走任意 OpenAI 兼容接口，能读写文件、跑 shell、联网、记事、定时、接个人微信。

亮点一览：

| 亮点 | 怎么做的 | 详见 |
|---|---|---|
| 19 内置 + 4 MCP 工具 | 内置装饰器注册；MCP 由 `conf/mcp.json` 拉起，名字带服务器前缀 | 工具怎么被调 / 常驻入口与工作进程 |
| 角色自定义 | 身份（`SOUL.md`，出厂带一份默认人设）、行为规则（`RULES.md`）、工程约定（`AGENTS.md`）都在 `conf/`，改文件下一轮生效 | system 从哪来 |
| 技能渐进式披露 | 只进索引「名字: 描述」，正文与附带文件按需读 | system 从哪来 |
| 多轮对话 | 一次会话一个 jsonl，`--resume` / `/resume` 随时接上，历史每轮从文件读 | 会话文件 |
| 定时任务 | `--cron` 每 10 秒扫 `jobs.json`，改文件不用重启 | 常驻入口与工作进程 |
| 微信聊天 | `--weixin` 扫码登录，一个微信号固定一个会话文件 | 常驻入口与工作进程 |
| 上下文自动压缩 | 超窗口 0.8 触发，头 3 尾 10 保护，被顶掉的原文留档 | 压到线了怎么办 |
| 工具调用兜底 | 只有一个调用出口：未知工具、坏参数、工具异常、超长结果都降级成一行文本 | 工具怎么被调 |
| 个性化记忆 | 每轮读两份记忆；写入落盘，下一轮就进 system | system 从哪来 |
| 工具审批 | 每个工具登记时只标一个：要不要人点头（`approve`，默认要）。只看不碰的写 `approve=False`，哪都发、不问；要点头的只读入口不发，第一次用问一次。批一次本会话全放行，不分本地还是 MCP | 谁能动手：审批与边界 |
| 子代理进程隔离 | 每个目标起独立子进程，10 并发、900s 超时；子进程带 `MINI_NO_APPROVER=1`，只发不要审批的工具；会话落临时目录 | 谁能动手：审批与边界 |

## 快速开始

    # 安装依赖 Python 3.10+
    python -m pip install -r mini_agent/requirements.txt

`conf/config.yaml` 整份照抄着用，只改 `model` 段（`base_url` / `api_key` / `default`）：

    model:
      base_url: http://xxx/v1
      api_key: sk-xxx
      default: 模型名

入口只有 `main.py` 一个，跑法分两类，示例都站在 `mini_agent` 外面写。

**跑起来**（都会进会话）：

| 跑法 | 行为 |
|---|---|
| `python mini_agent/main.py "问句"` | 单轮：新开一个会话文件，跑一轮，答完退出 |
| `python mini_agent/main.py --chat` | 多轮：整个交互只对应一个会话文件，历史每轮从文件读 |
| `python mini_agent/main.py --resume <id>` | 带问句 = 在那个会话里跑一轮；不带问句 = 进多轮并先回放历史 |
| `python mini_agent/main.py --cron` | 常驻：每 10 秒扫 `conf/jobs.json`，到期的任务跑一轮 |
| `python mini_agent/main.py --weixin` | 常驻：个人微信 bot，扫码登录后私信即对话 |

**看一眼就退**（不进会话）：

| 跑法 | 打什么 |
|---|---|
| `python mini_agent/main.py --ping` | 发一句「只回复两个字母: OK」，验证接口通不通——第一次先跑它 |
| `python mini_agent/main.py --tools` | 全部工具与参数，内置 + MCP 拼成一份（带 `*` 为必填）；会先连 MCP，好让这里和真跑看到同一份表 |
| `python mini_agent/main.py --sessions` | 历史会话：id / 条数 / 工具 / model / 首句，按文件 mtime 倒序，最多 `limits.session_rows` 条 |
| `python mini_agent/main.py --help` | 打印用法就退出 |

`--chat` 里的斜杠命令（微信里同一套，去掉 `/exit`）：

    /new             开启新会话
    /resume <id>     切回某次会话并回放
    /sessions        列出历史会话
    /exit            退出

## 目录

```
mini_agent/
├── main.py          参数解析与各入口分发
├── loop.py          一轮主循环：压缩 → 调模型 → 顺序跑工具 → 落盘 → 无 tool_calls 收尾
├── registry.py      @tool：签名转 JSON Schema；call 是唯一执行点
├── gate.py          审批闸门：要审批的工具问一次，判在 registry.call
├── context.py       系统提示词三层、token 估算、压缩
├── session.py       一会话一 jsonl，读写与压缩回写
├── llm.py           官方 openai SDK，非流式 chat/completions；失败也返回同形状消息（`[API 失败]` + `failed`）
├── config.py        ROOT/CONF/OUT/SKILLS/SESSIONS + 读 conf/config.yaml + conf/*.json（`dump` 统一缩进与收尾）+ 原子写
├── ui.py            加锁打印（一个 log，label 决定 stdout/stderr）、超长结果落盘
├── mcp_client.py    MCP stdio 客户端，工具名 mcp_<服务器>_<工具>
├── pyworker.py      execute_code 的常驻工作进程（子进程入口，不是工具）
├── cron.py          --cron：每 10 秒扫 jobs.json
├── weixin.py        --weixin：iLink bot，按人分会话
├── requirements.txt 七个外部依赖（Python 3.10+）
├── tools/           每个文件一组同名工具，import 即注册：files / shell / web / state / skills / tasks
├── conf/            配置与状态，平铺一层
│   ├── config.yaml        全部参数（model / agent / context / approval / limits，5 段 32 项）
│   ├── SOUL.md            身份：出厂一份默认人设，直接改文件，下一轮生效
│   ├── RULES.md           行为规则：工具约定 + 执行纪律
│   ├── AGENTS.md          工程约定，整篇进 system
│   ├── COMPACT.md         压缩摘要模板，{target} 是 token 预算
│   ├── jobs.json          定时任务
│   ├── mcp.json           外部工具服务器
│   ├── MEMORY.md          笔记（出厂没有；第一次 persona 写 target=memory 时生成）
│   ├── USER.md            用户画像（出厂没有；第一次 persona 写 target=user 时生成）
│   ├── TODO.json          待办（出厂没有；第一次 todo 写时生成）
│   ├── weixin_auth.json   微信登录态（出厂没有；--weixin 扫码成功后由 SDK 写）
│   └── weixin_chats.json  谁对应哪份会话（出厂没有；那个号的第一条消息进来时写）
├── skills/          <名字>/SKILL.md，自己往里放；不进版本库
├── sessions/        会话 jsonl（出厂没有；第一个会话落到这里时建目录）
└── out/             运行时产物：cron 日志、后台进程日志、超长工具结果全文（出厂没有；入口启动时建目录）

```

## 分层

分层是自下而上的，import 方向单向，没有环：

    config（路径 + 读 yaml）
    → gate（审批闸门；顶层只依赖 config，registry 延迟导入避免成环）
    → registry（工具注册表）
    → llm（模型）/ session（落盘）/ tools/*（工具）/ mcp_client（外部工具）
    → context（提示词 + 压缩，依赖 llm）
    → loop（一轮主循环）
    → cron / weixin（两个常驻入口）
    → main（参数解析与分发）

## 一次请求怎么走

入口定两件事、建一次客户端、拼一次 system，然后进主循环：最多 25 圈「模型 → 工具」，每一步落盘。

**入口**

- 谁能批：终端当场问；管道接走的对话问不到人，按 `approval.noninteractive` 定（默认拒）；微信发手机，这个号的下一条消息算答复；定时和子代理没人守着，要点头的工具干脆不发。
- 没人点头：定时和子代理设 `registry.APPROVER = False`，工具表里只剩 8 个不要审批的读工具。
- 列工具先把 MCP 连上；列会话不建客户端；ping 一句话返回。
- 单轮、多轮、续聊、定时、微信共用一个主循环。

### 一轮里真正发生的事

- 选会话文件：时刻 + 进程号，同秒加序号；读只收活行。
- 拼 system：每轮重拼、全部现读；新会话写三行头（模型名 / system 快照 / 工具表）。
- 量上限：数记忆字符和技能数，超了给模型一句提醒，不拦写入。
- 先落盘再发：问句 = 用户的话 + 节拍提醒 + 上限提醒，落盘同一条。节拍每 10 个用户轮次一条，要不要写记忆、存技能由模型自己定。
- 循环：到线先压 → 问一次 → 失败回「API 失败」并落「本轮中断」→ 没要工具就是答案。
- 跑工具：按模型给的顺序一个个跑，每步落盘。
- 25 步用完：加一句「用上面结果直接答」，再问一次不带工具；这句也落盘，续聊时看得见。
- 所有调用一个出口：未知工具、坏参数、异常、超长都降成一行文本，一轮不会因为某个工具崩。

### system 从哪来

- 稳定：`SOUL.md` + `RULES.md`。
- 半稳定：`AGENTS.md` 整篇 + 运行环境（工作根、模型、窗口、压缩线、会话目录）。
- 易变：技能索引 + 两份记忆 + 日期。
- 每轮重拼，改文件下一轮就生效；技能只进索引（一行「名字: 描述」），正文和附带文件按需读。

### 压到线了怎么办

- 线：窗口 131072 × 0.8 = 104857 token。每轮终端打一行：压没压、为什么没压。
- 估：汉字和全角 1 字 1 token，其余 3 字符 1 token，每条 +8；system 那条也在里面，工具表不占消息、不算。
- 切：头 3 条；尾 10 条、预算窗口 × 0.15；中间按 `conf/COMPACT.md` 写摘要（窗口 × 0.05，六节，带路径和报错原文）。
- 不切工具组（切中间会留孤儿行，接口直接 400）；头末尾带工具调用就再退一条。
- 摘要失败这轮不压，原样发。
- 被顶掉的原文留在文件里标「已压缩」，读时跳过，续聊提一句「另有 N 条」。

### 会话文件

- 一会话一个 `sessions/*.jsonl`，纯文本，能 grep。
- 头三行：模型名 / system 快照 / 工具表（正常 23 个，只读 8 个，MCP 没挂上少 4 个）。
- 之后一条消息一行；压缩回写只把 system 那行刷成当时那份。
- 读只收消息行；列会话给「工具数、活行数」。
- 搜历史只搜正文，不含快照、工具表、已压缩原文。
- 改写原子（临时文件换名）；会话编号正则校验。

### 工具怎么被调

- 注册：装饰器 + 签名推参数表。
- 一个标签：要不要审批。外部 MCP 一律按要审批算，不单列一类。
- 结果超 9000 字符落 `out/`，回前七成 + 截断说明 + 尾巴三成。
- 只读入口（定时任务、子代理）只发不要审批的工具；工具表全程一份，不逐轮开关。

### 十九个工具，六组

| 组 | 工具 | 要点 |
|---|---|---|
| 文件 | `read_file` `write_file` `patch` `search_files` | 读带行号分页（200 行）；写整份覆盖、查语法、强制 LF；改只做原文替换；搜是正则，超 400KB 跳过 |
| 执行 | `shell` `process` `execute_code` | shell 用 git-bash、前台 120 秒、后台落 `out/`；进程表在内存；代码在独立进程 |
| 联网 | `web_search` `web_extract` `browser_dom` | 百度 → 必应 → 搜狗；抓取转文本、只接 http/https；浏览器只读 DOM |
| 状态 | `persona` `todo` `session_search` | 笔记 2200 / 画像 1375 字符，`§` 分隔；待办在 `TODO.json`；搜历史只搜正文 |
| 技能 | `skills_list` `skill_view` `skill_manage` | 索引一行描述；正文按需读；名字有白名单 |
| 任务 | `delegate_task` `cronjob` `clarify` | 子进程只读、900 秒、10 并发；定时四种操作；提问不套确认 |

### 常驻入口与工作进程

- 定时：每 10 秒扫 `jobs.json`，先写「上次」再跑；会话用临时文件，答案追加到 `out/<名字>.log`；任务串行。
- 微信：SDK 管扫码和长轮询，一个号固定一个文件；300 秒内去重；agent 在主线程、收发在后台；审批发手机，回 y 放行，不回死等。
- MCP：`conf/mcp.json`，只支持 stdio，启动连一次、改完要重启；工具名带服务器前缀，调用 120 秒超时。
- execute_code：独立进程，一行一 JSON；变量保到重置，120 秒没回就杀掉重起。

### 谁能动手：审批与边界

- 两道：不要审批的（读文件、搜、联网）直接过；要审批的（含记忆、待办、MCP）第一次问一次，批了本会话全放行。
- 「本会话」= 启动或 `/new` 到下个 `/new` / `/resume`，切会话就清掉。
- 路径不设边界，靠审批不靠路径；抓网页只接 http/https；技能名白名单、附带文件不出技能目录；密钥不打印。
- 代价：批过一次，`rm -rf /` 和外部 MCP 都不再问。

### 旋钮全在 config.yaml

`conf/config.yaml` 五段 32 项，一律按「段.键」取，代码里不留默认值。

| 段 | 项 | 都管什么 |
|---|---|---|
| `model` | 6 | 地址、密钥、模型名、窗口（压缩按它算）、温度、超时 |
| `agent` | 2 | 一轮最多几步、每几个用户轮次挂一次提醒 |
| `context` | 5 | 压缩线、头尾保护条数、摘要和尾段占窗口的比例 |
| `approval` | 2 | 问不问（ask / allow / deny）、没人能答时放不放（默认 deny） |
| `limits` | 17 | 各类长度和条数：工具结果 9000、读文件 200 行、搜索 50 条、抓网页 12000 字符、笔记 2200、画像 1375 等 |

实现常量（shell 120 秒、定时 10 秒、子代理 900 秒、MCP 120 秒）留在各模块顶部。配置现读不缓存，改完下一轮就生效。
