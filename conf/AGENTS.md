# 工程约定

单进程 agent：一个 Python 包、19 个内置工具、OpenAI 兼容接口，状态全在包内，整个目录可搬。

## 目录

    main.py 一个入口（单轮 / 多轮 / 续聊 / 常驻 / 自检）；loop.py 一轮（压缩 → 模型 → 串行跑工具）；registry.py 签名转 schema 并分发
    context.py 提示词三层与压缩；session.py 一会话一 jsonl 的读写；llm.py / config.py / ui.py
    tools/ 六组工具；pyworker.py execute_code 的子进程；mcp_client.py、cron.py、weixin.py 三个外围接入
    conf/ 四个 md（AGENTS / SOUL / RULES / COMPACT）加 config.yaml、jobs.json、mcp.json；sessions/ 会话；test/ 测试探针；out/ 运行时产物；skills/ 技能；conf/ 的 MEMORY.md、USER.md、TODO.json、weixin_*.json 出厂没有，第一次用到才生成

## 加一个工具

1. `tools/xxx.py` 写普通函数，加 `@tool("名字", "一句话说明")`。
2. 类型注解自动变 JSON Schema，带默认值即非必填；`tools/__init__.py` 的 import 里加模块名。
3. 返回字符串，超长交给 `ui.clip()` 落盘。

## 约定

- 七个外部依赖（PyYAML、openai、mcp、pypdf、openpyxl、wechatbot-sdk、qrcode）之外只用标准库；LF；注释写 WHY；中文引号用「」；模块 docstring 一行职责。
- 参数只认 `conf/config.yaml`（`model` / `agent` / `context` / `approval` / `limits`），取用走 `config.get("段.键")`：模型看见什么、能跑多久、一次写多长都在这里，代码不留默认值、不做启动校验，缺项和写错在用到它的地方直接报错。工具内部的实现常量（子进程超时、轮询间隔、落盘保留份数）留在各模块顶部，一个数只写一处。
- 兜底只有一处：`registry.call` 把工具抛的异常转成一行文本交给模型；别处只包已知会失败的调用（子进程超时、API 失败、语法检查、入口循环），不写通用 `try/except`。
- 进 system 的 md 五处：`conf/SOUL.md`（身份）、`conf/RULES.md`（工具约定 + 执行纪律）、`conf/AGENTS.md`（本文件，整篇）、`conf/MEMORY.md`（笔记）、`conf/USER.md`（画像）；技能只进名字和描述。`conf/COMPACT.md` 是压缩用的模板，不进 system。`SOUL.md` 出厂带一份默认人设，改它下一轮生效；`MEMORY.md` / `USER.md` 出厂没有这两个文件（当空库算），走 `persona`（`target=memory` / `user`）或直接写文件，第一次写才生成。
- 版本库：代码、`conf/` 的 md/yaml/json 全提交；被挡的是运行时状态——`conf/MEMORY.md`、`conf/USER.md`、`conf/TODO.json`（第一次写才生成）、`conf/weixin_auth.json`（登录态）、`conf/weixin_chats.json`、`conf/.state.lock`、`conf/.*.tmp`、`sessions/`、整个 `out/` 和 `test/`（一次性测试）。`skills/` 也不进库：技能是本地积累，跟具体机器绑定。`config.yaml` 带 api_key，仓库别挂远端。
- system prompt 每轮按 `conf/` 现状重拼，改完下一轮就生效（代价是前缀每轮可能变，prefix cache 不稳定）；压缩只有 `context.compact()` 一处。

## 验证

    python mini_agent/main.py --ping              # 接口通不通
    python mini_agent/main.py "只回答两个字：ok"   # 回显正常
