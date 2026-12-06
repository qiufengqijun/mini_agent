"""持久状态：conf/MEMORY.md（你的笔记）、conf/USER.md（用户画像），外加只读的历史会话检索。
write_file / patch / shell 也能直接改这两份（不拦）；走这里才有条目校验、字符上限和统一的存盘格式。
条目之间是独占一行的 §，动作是 add / replace / remove / list。
记忆不去重、不截断：写进去什么就原样存盘、原样进 system prompt（system 每轮重拼，下一轮就生效）。
超上限（limits.memory_chars / limits.user_chars / 技能个数）不拦写入，只在下一轮问句后带一句提示、终端另打一行，让模型自己删改。
session_search 是同组的只读工具：sessions/*.jsonl 也是本机的持久状态，只是这里不写。
"""

import json, os, re, time

from .. import config, session
from . import skills
from ..registry import tool

FILES = {"memory": "MEMORY.md", "user": "USER.md"}
TITLES = {"memory": "记忆（你的笔记）", "user": "用户画像（用户是谁）"}
LIMITS = {"memory": "limits.memory_chars", "user": "limits.user_chars"}  # 两库上限各配一项，数值不同
RULE = "═" * 46
SEP = "\n§\n"
_SPLIT = re.compile(r"\n\s*§\s*\n")  # 编辑器手改常给 § 那行留空格：容忍它，否则整库会并成一条
LOCK = ".state.lock"  # 跨进程互斥：两个入口同时读-改-写，后写的会把先写的那条整个盖掉


def _clean(s: str) -> str:
    """去首尾空白、行尾统一成 LF：模型给的多行文本常带 \r\n，直接落盘会混两种行尾。"""
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def _lock() -> bool:
    """拿锁最多等 3 秒；上一个进程崩在中间留下的锁超过 10 秒就当它没了。"""
    p = config.CONF / LOCK

    for _ in range(300):
        try:
            os.close(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - p.stat().st_mtime > 10: p.unlink()
            except OSError:  # 正好被别的进程放掉了：下一轮自己就拿到了
                pass
            time.sleep(0.01)
    return False


def _items(target: str) -> list[str]:
    p = config.CONF / FILES[target]

    if not p.exists(): return []
    return [x.strip() for x in _SPLIT.split(p.read_text(encoding="utf-8-sig")) if x.strip()]  # utf-8-sig：记事本存的 BOM 不进第一条


@tool("persona", "持久状态：action=add/replace/remove/list，target=memory/user（memory 你的笔记、user 用户画像）；条目之间是独占一行的 §")
def persona(action: str, target: str, content: str = "", old_text: str = "") -> str:
    # target 必填：没有默认值，漏传直接报错，逼模型每次都显式挑库

    if target not in FILES: return f"ERROR target={target}（memory/user）"

    if not _lock():  # 读-改-写整段上锁，不然两个入口同时改会丢条目
        return "ERROR 记忆库正被别的入口改，等了 3 秒没轮到——稍后再试"
    try:
        return _edit(target, action, content, old_text)
    finally:
        (config.CONF / LOCK).unlink(missing_ok=True)


def _edit(target: str, action: str, content: str, old_text: str) -> str:
    items = _items(target)

    if action == "list": return f"{target} {len(items)} 条 {len(SEP.join(items))} chars\n" + SEP.join(items)

    if action in ("add", "replace") and _SPLIT.search("\n" + _clean(content) + "\n"):  # 单独一行的 § 写进去会被切成两条
        return "ERROR content 里有单独一行的 §（那是条目分隔符）：并成一段，或把它写在同一行里"
    if action == "add":
        if not content.strip(): return "ERROR content 为空"
        items.append(_clean(content))
    elif action in ("replace", "remove"):
        if not old_text.strip():  # "" 在哪条里都命中，不挡会把整个库清空
            return f"ERROR old_text 为空（现有 {len(items)} 条，先 persona action=list 看原文）"
        i = next((i for i, x in enumerate(items) if old_text in x), None)  # 只动第一条命中的：短子串会同时命中好几条

        if i is None: return f"ERROR old_text 未命中（现有 {len(items)} 条）"

        if action == "replace":
            if not content.strip(): return "ERROR replace 的 content 为空（要删条目用 remove）"
            items[i] = _clean(content)
        else: items.pop(i)
    else: return f"ERROR action={action}（add/replace/remove/list）"
    out = SEP.join(items)
    cap = config.get(LIMITS[target])
    config.save(config.CONF / FILES[target], out + "\n" if out else "")
    return f"OK {len(out)} chars 条数={len(items)}" + (f"（超上限 {cap}，下一轮会提醒压短）" if len(out) > cap else "")


def render(target: str) -> str:
    """单个记忆库的 system prompt 块：分隔线 + 标题[字符数] + 条目。"""
    items = _items(target)

    if not items: return ""
    body = SEP.join(items)
    return f"{RULE}\n{TITLES[target]} [{len(body)} chars]\n{RULE}\n{body}"


def memory_block() -> str:
    return "\n\n".join(x for x in (render("memory"), render("user")) if x)


def hints() -> tuple[str, str]:
    """(给用户看的, 给模型看的)：记忆 / 用户画像 / 技能哪样超了上限；都正常就是两个空串。每轮把现状读一遍。"""
    over = []

    for t in TITLES:
        body, cap = SEP.join(_items(t)), config.get(LIMITS[t])  # config.get 每次都重读 yaml，每个库只取一次

        if len(body) > cap: over.append(f"{(config.CONF / FILES[t]).name} {len(body)}/{cap} 字符")
    k, cap = skills.count(), config.get("limits.skills")

    if k > cap: over.append(f"技能 {k}/{cap} 个")

    if not over: return "", ""
    who = f"超上限：{'、'.join(over)}"
    return (f"{who}——让模型删改到限内，或自己动手", f"\n\n<system-reminder>{who}。回答前先降下来：记忆条目用 persona 把过时或重复的 replace 短、remove 掉，技能用 skill_manage delete 删掉不用的；降不下来也先回答。</system-reminder>")


@tool("todo", "任务清单，落盘 conf/TODO.json；merge=false 整表替换")
def todo(todos: list | None = None, merge: bool = False) -> str:
    p = config.CONF / "TODO.json"
    cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []

    if todos is None: return json.dumps(cur, ensure_ascii=False)

    if not merge: cur = []

    for t in todos:
        if not isinstance(t, dict) or "id" not in t:
            return "ERROR todos 每项要是对象且带 id，例如 [{\"id\":\"t1\",\"content\":\"写测试\",\"status\":\"pending\"}]"
        i = next((i for i, x in enumerate(cur) if x.get("id") == t.get("id")), None)  # 原地改：挪到末尾会悄悄改掉优先级顺序

        if i is None: cur.append(t)
        else: cur[i] = t
    config.dump(p, cur)
    return json.dumps(cur, ensure_ascii=False)


@tool("session_search", "在本机历史会话里找关键词（sessions/*.jsonl）", approve=False)
def session_search(query: str, limit: int | None = None) -> str:
    limit = limit if limit is not None else config.get("limits.session_rows")
    w = config.get("limits.session_snippet_chars")
    q = query.strip().lower()

    if not q:  # 空串 find() 永远命中，会把整个库倒出来
        return "ERROR query 不能为空"
    hits = []

    for f in sorted(config.SESSIONS.glob("*.jsonl"), reverse=True):
        rows = list(session.lines(f))
        cur = next((i for i, _, m in reversed(rows) if m.get("role") == "user" and not session.archived(m)), None) if f == session.CURRENT else None

        for i, _, m in rows:  # 只搜 content：行里的 time/role 也带关键词，搜整行会整库命中
            if not session.live(m) or i == cur:  # 元信息/系统提示词/坏行/存档不算对话；这一轮刚问的那句也不算历史
                continue
            pos = m["content"].lower().find(q)

            if pos < 0: continue
            hits.append(f"[{f.stem}] {m['role']}: ……{m['content'][max(0, pos - w // 3):pos + w]}……")  # 关键词周围：前截三分之一宽度，后给整个宽度

            if len(hits) >= limit: return "\n".join(hits)
    return "\n".join(hits) or "(无匹配；sessions/ 里是本机跑过的所有会话)"
