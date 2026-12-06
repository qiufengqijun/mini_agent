"""会话存盘与恢复：一次会话一个 jsonl（头三行 meta / system / tools），能原样重看。
meta 记 model；tools 那行同样是一条 msg（role 是 tools），content 就是当时原样发给模型的 tools[]，load() 摘进 info["tools"]，不混进对话。
每行都带 type（记录类型 meta/msg）和 time（`2026-12-02 16:47:12`，一眼能看出隔了几天）；用量跟在 assistant 行上，
一轮总账 = 各步相加。system 那行是开局时拼的，压缩回写时换成当时那份（每轮实际用的提示词由 loop 重拼），
load() 把它摘进 info["system"]，不进 messages。
文件按「头 | 中段原文 | 摘要 | 尾」排：被压缩掉的原文就地留着、加 archived 字段，
load() 跳过这些存档行——上下文里由摘要顶上。
"""

import json, os, re, time
from pathlib import Path

from . import config
from .ui import log

ARCHIVED = "archived"  # 存档行标记：被摘要顶掉的原文，留档不进上下文
_MINTED: set[Path] = set()  # 本进程发出去的文件名；文件要等第一次写才存在，只看 exists() 会重发同一个名字
CURRENT: Path | None = None  # 本进程最近写的会话文件；state.py 靠它跳过刚问的那句


def new_file():
    """新会话文件；文件名带 pid，避免并行子代理落在同一秒同一文件。"""
    base = f"{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
    p = config.SESSIONS / f"{base}.jsonl"
    n = 0

    while p.exists() or p in _MINTED:  # 同进程同一秒再开一个（cron 多任务同时到期、chat /new）
        n += 1
        p = config.SESSIONS / f"{base}_{n}.jsonl"
    _MINTED.add(p)
    return p


def append(path, type_: str = "msg", **record) -> None:
    """追加一行；值为 None 的键不写（接口不认 null 的 tool_calls）。"""
    global CURRENT
    path = CURRENT = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")

    with path.open("a", encoding="utf-8", newline="\n") as fp:
        fp.write(json.dumps({k: v for k, v in {"type": type_, "time": stamp, **record}.items() if v is not None}, ensure_ascii=False) + "\n")


def archived(r: dict) -> bool:
    """这条是不是被摘要顶掉的存档行。"""
    return bool(r.get(ARCHIVED))


def live(r: dict) -> bool:
    """这行算不算对话：load / rewrite / 重看都用这一个判断，正常行的序号才和内存对得上。"""
    return not archived(r) and r.get("type", "msg") == "msg" and r.get("role") not in (None, "system", "tools") and r.get("content") is not None


def rewrite(path, system: str, msgs: list[dict], head: int, tail: int) -> None:
    """压缩后整段回写，文件按「头 | 中段原文 | 摘要 | 尾」排。
    活行照抄盘上那几条——time 和字段顺序一个字不动；msgs 只用它第 head 条，也就是摘要。
    中段原文就地留档、加 archived 标记，位置不动，翻开就是从头到尾的完整对话。
    tail 是压缩后尾巴的条数（compact 给的）：盘上活行减它就是被压掉的条数。
    """
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    meta, sysrow, toolsrow, recs = {}, {}, {}, []

    for _, _, r in lines(path):
        if r.get("type") == "meta": meta = r
        elif r.get("role") == "system": sysrow = r
        elif r.get("role") == "tools": toolsrow = r  # 单独写在头部：混到下面会被当坏行，就不在头三行里了
        else:  # 坏行（手改过、别的工具写的）原样留着，别让压缩当场炸
            recs.append(r)
    alive = [r for r in recs if live(r)]

    # 盘上正常行比内存少（手改过）就归 0，摘要放末尾
    cut = max(0, len(alive) - tail)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    summary = {"type": "msg", "time": stamp, **msgs[head]}
    body, i = [], 0

    for r in recs:
        if not live(r):  # 先前压掉的原文、改过的坏行：原样留着；坏行不占正常行序号，占了摘要就插错位置
            body.append(r)
            continue
        if i == cut: body.append(summary)  # 摘要紧挨着尾巴第一条
        body.append({**r, ARCHIVED: True} if head <= i < cut else r)  # 中段就地转成存档行，不进上下文
        i += 1
    if cut >= len(alive): body.append(summary)

    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fp:
            # 头几行的 time 沿用会话开头那次的：全文件每行都有 type 和 time
            meta_row = {"type": "meta", "time": meta.get("time", stamp), "model": meta.get("model", "")}
            meta_row.update({k: v for k, v in meta.items() if k not in meta_row})  # 首行其余字段（老会话里 tools 还在首行）原样带过去：压缩不是重开会话
            fp.write(json.dumps(meta_row, ensure_ascii=False) + "\n")
            fp.write(json.dumps({"type": "msg", "time": sysrow.get("time", stamp), "role": "system", "content": system}, ensure_ascii=False) + "\n")

            if toolsrow: fp.write(json.dumps(toolsrow, ensure_ascii=False) + "\n")

            for r in body: fp.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, path)  # 先写临时文件再换名：写到一半断电也不会留下半个会话
    finally:
        tmp.unlink(missing_ok=True)  # 换名成功后它已经不在；换名失败时别把半个文件留在原地


def lines(path):
    """逐行解析成 (行号, 原文, 记录)；写盘被中断留下的半行跳过，并报一声是哪个文件第几行。"""
    path = Path(path)

    if not path.exists(): return  # rewrite / 重看可能赶在文件第一次写之前

    for i, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        try:
            yield i, raw, json.loads(raw)
        except json.JSONDecodeError:
            log(f"跳过坏行 {path.name}:{i}")


def load(path) -> tuple[dict, list[dict]]:
    """读回 (meta, messages)；messages 可直接当 history 喂给 agent。"""
    path = Path(path)
    info, msgs = {}, []

    if not path.exists(): return info, msgs

    for n, _, r in lines(path):
        kind = r.get("type", "msg")

        if kind == "meta": info = r
        elif r.get("role") == "tools":  # 发给模型的那份 tools[]：不是对话，只给 --sessions 数个数、翻文件看
            info["tools"] = r.get("content") or []
        elif kind != "msg":  # 只有 msg 算对话；meta 之外的记录留给翻文件的人
            continue
        elif "role" not in r or r.get("content") is None:  # 手改过的行、别的工具写的行：跳过它，别整场会话一起崩
            log(f"跳过残行 {path.name}:{n}")
        elif archived(r):  # 已压缩的原文：这轮上下文里由摘要顶替
            continue
        elif r["role"] == "system":  # 开局的 meta / system / tools：只给人看，不混进对话（提示词每轮重拼）
            info.setdefault("system", r["content"])
        else:
            msgs.append({k: r[k] for k in ("role", "content", "tool_calls", "tool_call_id", "name") if r.get(k) is not None})  # 值为 None 的键不写回：接口不认 null
    return info, msgs


def sessions_text() -> str:
    """会话列表：id / 条数 / 工具 / model / 首句。终端和微信共用这一份格式。"""
    files = sorted(config.SESSIONS.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = [f"{'id':<21} {'条数'}  {'工具'}  {'model':<18} 首句"]

    for f in files[:config.get("limits.session_rows")]:
        info, msgs = load(f)
        first = next((m["content"] for m in msgs if m["role"] == "user"), "")
        preview = " ".join(first.split())[:config.get("limits.preview_chars")]
        tools = len(info["tools"]) if info.get("tools") else "-"  # 第三行 tools 行的条数；老会话没这行就显示 -
        out.append(f"{f.stem:<21} {len(msgs):>4}  {str(tools):>4}  {info.get('model', '-'):<18} {preview}")
    return "\n".join(out)


def find(sid: str) -> tuple[Path | None, str]:
    """按 id 找会话，返回 (文件, 打错时给人看的那句)。"""
    sid = (sid or "").strip().removesuffix(".jsonl")  # 从 --sessions 连后缀一起复制来的也认
    p = config.SESSIONS / f"{sid}.jsonl"

    if re.fullmatch(r"\d{8}_\d{6}_\d+(_\d+)?", sid) and p.exists(): return p, ""  # 带 / 或 .. 的 id 一律当不存在
    return None, f"没有这个会话: {sid}，--sessions 看列表"
