"""turn 主循环：模型 → 工具 → 模型，直到模型不再要工具；同一轮的多个工具调用按顺序跑。
usage 挂在每条 assistant 消息上（in = 这次整个 prompt，out = 这次回答）；终端只报最后一步——它的 in 已含前面每一步的前缀，累加只会把前缀重复算，各步明细翻 jsonl。
system prompt 每轮按 conf/ 里的当前内容重拼——改了技能、记忆、AGENTS.md 下一轮就生效；
文件里的 system 行是开局时那份，压缩回写时换成当时拼的，翻文件和 --resume 时对着看。
"""

import json
from pathlib import Path

from . import config, llm, session, ui
from .context import STEP_OUT, build_prompt, compact, real_user
from .registry import call, specs
from .tools import skills  # import 即注册全部工具；skills.index() 用来拼 system prompt
from .tools.state import hints, memory_block

NUDGE = ("\n\n<system-reminder>第 {t} 轮，答完回看这 {n} 轮做两件事：①有该长期记住的（偏好 / 纠正 / 界线进 USER.md，环境 / 工具事实进 MEMORY.md）"
         "就用 persona 静默写进去（target=user/memory，同一件事先 replace），没有就忽略；"
         "②现有 {k} 个技能：这几轮反复用到的做法要不要存成新技能（create）、老的有没有该改的（skill_manage patch）——自己定，别问用户。</system-reminder>")
EMPTY = "(空回答)"  # 模型整轮没吐字时的占位：终端要看得见，退出码也要能判出来


def _failed_row(err: str) -> str:
    """失败落盘的占位行：接口原话压成一行写进历史——下一轮模型和翻文件的人都知道这轮断在哪。"""
    text = " ".join(err.replace("[API 失败]", "").split())[:200]  # 原话可能带换行和整段堆栈
    return f"[本轮中断：API 失败·{text}]" if text else "[本轮中断：API 失败]"


def _tool_row(spec: dict, content: str) -> dict:
    """一条工具结果的形状；tool_call_id 是它和请求方对上的凭证。"""
    return {"role": "tool", "tool_call_id": spec["id"], "name": spec["function"]["name"], "content": content}


def _parse_args(spec: dict) -> tuple[dict | None, str]:
    """解出参数；解不了返回 (None, 报错文本)。[tool] 回显和真正调用共用这一次解析。"""
    raw = spec["function"].get("arguments") or "{}"

    try:
        a = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"ERROR 参数不是合法 JSON: {e}（原文: {raw}）"
    return (a, "") if isinstance(a, dict) else (None, f"ERROR 参数必须是 JSON 对象，收到 {type(a).__name__}")


def _nudge(history: list[dict]) -> str:
    """每 agent.nudge_every 个用户轮次挂一条提醒：记忆要不要写、技能要不要新增或修改。"""
    every = config.get("agent.nudge_every")
    turns = sum(1 for m in history if real_user(m)) + 1  # 摘要行和收尾指令都以 user 身份出现，不能算一轮

    if not every or turns % every: return ""
    return NUDGE.format(t=turns, n=every, k=skills.count())


def agent(question: str, session_file: Path | None = None, log=None) -> str:
    """跑一轮问答，返回最后的回答文本。
    session_file 给了就续写那个会话（历史从文件里取），不给就新开一个。
    log(text, label=None) 给了就逐条回显 [tool] / [assistant] / [usage]；不给就全程静默（cron、子任务）。
    """
    session_file = Path(session_file) if session_file else session.new_file()
    _, history = session.load(session_file)
    system = build_prompt(llm.model, skills.index(), memory_block())  # 每轮重拼：技能、记忆、AGENTS.md 改完下一轮就生效

    if not session_file.exists() or not session_file.stat().st_size:  # 新会话先把当时的 meta / system / tools 记成头三行，翻文件时能对着看
        session.append(session_file, type_="meta", model=llm.model)
        session.append(session_file, role="system", content=system)
        session.append(session_file, role="tools", content=specs())  # content 就是发给模型的那个数组：翻文件能看清当时挂了哪些工具
    to_user, to_model = hints()

    if log and to_user:  # 超上限：先让用户看见，模型那边由 to_model 提醒压短
        log(to_user)
    messages = [{"role": "system", "content": system}] + history
    ask = question + _nudge(history) + to_model  # 提醒只挂这一轮：存盘的是真发出去的那条，重看、压缩后都对得上
    messages.append({"role": "user", "content": ask})
    session.append(session_file, role="user", content=ask)  # 先存盘：这轮崩了问题也留得住
    steps = config.get("agent.max_steps")
    msg, finished, usage = {"content": ""}, False, {"in": 0, "out": 0}

    for _ in range(steps):
        messages, head_n, tail_n = compact(messages, log)

        if head_n is not None:  # 压过：摘要插回原位，被它顶掉的原文就地留档
            session.rewrite(session_file, system, messages[1:], head_n, tail_n)
        msg = llm.chat(messages, use_tools=True)
        usage = msg.pop("usage")

        if msg.pop("failed", False):  # 请求本身失败：原话打到终端，历史里补一条带摘要的占位
            if log: log(msg["content"], label="assistant")
            session.append(session_file, role="assistant", content=_failed_row(msg["content"]))  # 这条必须写上：不然历史停在 tool_calls 上，下次请求直接 400
            finished = True
            break
        calls = msg.get("tool_calls") or []

        if not calls: msg.pop("tool_calls", None)  # 没调用就整个键去掉：null 和空数组接口都不认
        messages.append(msg)
        session.append(session_file, role="assistant", content=msg["content"], tool_calls=calls or None, usage=usage)

        if log and msg["content"]: log(msg["content"], label="assistant")

        if not calls:
            finished = True
            break
        parsed = [(c, *_parse_args(c)) for c in calls]  # 参数只解一次：回显和调用用的是同一份

        if log:  # 开工前先报一声：工具名 + 人话参数（读哪个文件、搜什么词…）
            for c, a, _ in parsed: log(ui.tool(c["function"]["name"], a or {}), label="tool")
        results = [_tool_row(c, err or call(c["function"]["name"], a)) for c, a, err in parsed]  # 按模型给的顺序一个个跑，写后读才不会读到旧内容
        messages += results

        for r in results: session.append(session_file, **r)
    if not finished:  # 步数用完了还想要工具：收走工具再问一次，让它把已有的东西讲完
        messages.append({"role": "user", "content": STEP_OUT})
        session.append(session_file, role="user", content=STEP_OUT)  # 和问句一样存盘：续聊、压缩后重看，看到的才是真发出去的那条
        msg = llm.chat(messages, use_tools=False)
        usage = msg.pop("usage")

        if msg.pop("failed", False):  # 收尾这次也失败：同样落占位行，别让历史停在工具结果上
            session.append(session_file, role="assistant", content=_failed_row(msg["content"]))
        else: session.append(session_file, role="assistant", content=msg["content"], usage=usage)
    reply = msg.get("content") or EMPTY

    if log:
        if not finished or not msg.get("content"):  # 收尾句在循环外问的；模型整轮没吐字时上面那行空内容也被跳过了——都得补一条，别让终端什么都不显示
            log(reply, label="assistant")
        log(f"in={usage['in']} out={usage['out']}", label="usage")  # 只报最后一步：它的 in 已含前面每一步，和 [history usage] 算法一样
    return reply
