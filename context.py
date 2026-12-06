"""系统提示词与上下文压缩。
提示词分三层：稳定层（身份/工具约定/纪律）、上下文层（项目约定 + 工作根 +
模型 + 会话目录）、易变层（技能索引 + 记忆 + 时间）。build_prompt() 每轮调一次，
按当时的文件内容重拼——改了技能、记忆、`conf/` 里的 md，下一轮就生效。
压缩：到窗口的 compact_at 就压。开头至少 protect_head 条与末尾一段（至少 protect_tail 条，
最多 tail_share 那么多 token）原样不动，中间段交给模型按模板写摘要；窗口在 model 段，预算是
context 段。旧摘要不在保护段里常驻，它会折进下一份新摘要。
"""

import json, time

from . import config, llm

SUMMARY_TAG = "【历史摘要】"  # 摘要行开头的标记：也是「这段已经压过」的凭证
STEP_OUT = "步数用完了，工具已收走。用上面已经拿到的结果直接回答，不要再要工具。"  # 走到步数上限时程序插的话：以 user 身份发，但用户没打过


def real_user(r: dict) -> bool:
    """这句是不是用户真打的：摘要和收尾指令是程序冒充 user 插的，重看、数轮次都不算。"""
    c = str(r.get("content") or "")
    return r.get("role") == "user" and not c.startswith((SUMMARY_TAG, STEP_OUT))


def _read(name: str) -> str:
    """读 conf/ 下的一个文本；没有就返回空串，调用方据此决定要不要加这一段。"""
    f = config.CONF / name
    return f.read_text(encoding="utf-8-sig", errors="replace").strip() if f.is_file() else ""


def build_prompt(model: str, skills: str, mem: str) -> str:
    """拼出完整 system prompt；每轮都调，按当时的 conf/ 重拼（改 RULES/AGENTS 下一轮就生效）。"""
    ctx = _read("AGENTS.md")
    env = f"## 运行环境\n工作根: {config.ROOT}\n模型: {model}\n上下文窗口: {config.get('model.window')} tok，{_limit()} tok 触发压缩\n会话文件: {config.SESSIONS}"
    volatile = [x for x in (skills, mem) if x] + ["当前日期: " + time.strftime("%Y-%m-%d")]
    return "\n\n".join(x for x in (_read("SOUL.md"), _read("RULES.md"), f"# 项目上下文\n\n{ctx}" if ctx else "", env, "\n\n".join(volatile)) if x)


def _tok(s: str) -> int:
    """按字符类别估 token：汉字/全角约 1 个字符 1 token，其余（ASCII、JSON、代码）约 3 字符 1 token。"""
    cjk = sum(1 for ch in s if ord(ch) > 0x2E80)
    return cjk + (len(s) - cjk) // 3


def ntok(messages: list[dict]) -> int:
    """粗估 token：正文 + 参数。实测少算 7% 上下，所以到上限比想的晚一点。"""
    return sum(_tok(m["content"]) + 8 + sum(_tok(json.dumps(c, ensure_ascii=False)) for c in m.get("tool_calls") or []) for m in messages)  # +8 是每条消息 role/分隔符的固定开销


def _limit() -> int:
    """压缩线：窗口 × compact_at。"""
    return int(config.get("model.window") * config.get("context.compact_at"))


def _tail_start(messages: list[dict], floor: int) -> int:
    """尾巴从哪条开始：先保单条数，超 token 预算就往前让，一条工具调用和它的结果一起走。"""
    start = _skip_tools(messages, max(floor, len(messages) - config.get("context.protect_tail")))
    budget = int(config.get("model.window") * config.get("context.tail_share"))

    while start < len(messages) and ntok(messages[start:]) > budget: start = _skip_tools(messages, start + 1)
    return start


def _skip_tools(messages: list[dict], start: int) -> int:
    """把切点挪到工具组之后：切在工具结果中间会留下没有请求方的 role=tool，接口直接 400。"""

    while start < len(messages) and messages[start].get("role") == "tool": start += 1
    return start


def compact(messages: list[dict], log=None) -> tuple[list[dict], int | None, int]:
    """到压缩线就压一次：头 + 摘要 + 尾巴，中间那段换成模型写的摘要。
    第二个值是摘要前面留了几条活行（没压、摘要没拿到、头尾挨在一起都是 None），
    调用方拿它把摘要插回文件里原来的位置，中间那几条原文就地留档。
    第三个值是压缩后尾巴的条数：rewrite 靠它算「盘上活行减尾巴」= 被压掉的条数，
    不用再从 msgs 反推——尾巴首条并进摘要时那个反推会错位。
    log 给了才报过程；cron / 子任务不给就静默。"""
    limit = _limit()

    if ntok(messages) <= limit: return messages, None, 0
    head_end = max(1, min(config.get("context.protect_head"), len(messages)))  # system 永远留在头上

    for i in range(1, head_end):  # 旧摘要不能赖在保护段里：它得折进这次的新摘要，否则永远是第一份
        if str(messages[i].get("content", "")).startswith(SUMMARY_TAG):
            head_end = i
            break
    while head_end and messages[head_end - 1].get("tool_calls"):
        head_end -= 1  # 头末尾那条在要工具：一起推进摘要段，别留下没有结果的 tool_calls
    tail_start = _tail_start(messages, head_end)

    # 最后一个 user 是当前任务：不切进摘要，整段留成尾巴，否则下轮模型不知道答什么
    # 装不下就按预算切；room 给尾巴：上限减头和摘要
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    room = limit - ntok(messages[:head_end]) - int(config.get("model.window") * config.get("context.summary_share"))

    if head_end <= last_user < tail_start and ntok(messages[last_user:]) <= room: tail_start = last_user

    if tail_start <= head_end:
        if log: log(f"压不动：{ntok(messages)}tok 里没有可压的中段（限 {limit}），这轮原样发", label="compact")
        return messages, None, 0
    dropped = messages[head_end:tail_start]
    middle = json.dumps(dropped, ensure_ascii=False)
    template = _read("COMPACT.md")

    if not template:  # 模板被删了：这轮宁可原样发，也别让模型按自己的格式写摘要
        if log: log("conf/COMPACT.md 不在，这轮不压", label="compact")
        return messages, None, 0
    prompt = template.replace("{target}", str(int(config.get("model.window") * config.get("context.summary_share"))))
    out = llm.chat([{"role": "system", "content": prompt}, {"role": "user", "content": middle}])
    text = out["content"].strip()

    if not text or text.startswith("[API 失败]"):  # 模型回的是错误原文：当没压，别把它写进历史
        if log: log(f"摘要没拿到，这轮先不压：{text[:200]}", label="compact")
        return messages, None, 0
    # 摘要的 role 和头的最后一条相反：连着两条 user，真问题会被埋进摘要里
    row = {"role": "assistant" if messages[head_end - 1].get("role") == "user" else "user", "content": SUMMARY_TAG + "\n" + text}
    tail = messages[tail_start:]

    # 尾巴第一条撞上摘要的 role：并进同一条。带 tool_calls 的不能并——并进来就丢了请求方，
    # 那几条工具结果就没人认领，接口报 400；宁可少并两条 assistant

    if tail and tail[0].get("role") == row["role"] and not tail[0].get("tool_calls"):
        row["content"] += "\n\n" + tail[0]["content"]
        tail = tail[1:]
    new = messages[:head_end] + [row] + tail

    if log:
        log(f"上下文压缩：{ntok(messages)}tok/{len(messages)}条 → {ntok(new)}tok/{len(new)}条（限 {limit}）", label="compact")
    return new, head_end - 1, len(tail)
