"""终端输出：一个 log。给了 label 走 stdout 加 [label]（对话），不给走 stderr（系统话）；一把锁防两行交错；超长结果存文件。"""

import os, sys, threading, time
from itertools import count

from . import config

_OUT = threading.Lock()  # cron 的答案在工作线程、退出提示在主线程，一行不能被劈开
_SPILL = count(1)


def tty() -> bool:
    """有没有人守着终端：stdin 被关时 sys.stdin 是 None，不能直接 isatty()。
    审批能不能 input() 问、读问句要不要打提示符，都看这一个判据。
    """
    return bool(sys.stdin and sys.stdin.isatty())


def log(*args, label: str | None = None) -> None:
    """label 给了 = 对话回显（stdout，[label] 前缀）；不给 = 系统提示（stderr）。
    分流是为了重定向：`> answer.txt` 只捞对话正文，`2>/dev/null` 只静音系统提示。
    """

    with _OUT:
        if label is None:
            print(*args, file=sys.stderr, flush=True)
            return
        text = " ".join(str(a) for a in args).strip("\n")  # 正文两头的 \n 吃掉：模型常以 \n\n 开头/结尾，原样打会多出空行
        print("\n" if label == "user" else "", end="", flush=True)  # [user] 前空一行，问答分段
        print(f"[{label}] {text}", flush=True)


def _short(v) -> str:
    """参数只留开头 100 字：[tool] 行永远一行。"""
    s = " ".join(str(v or "").split())
    return s if len(s) <= 100 else s[:100] + "…"


LABELS = {
    "read_file": lambda a: f"读取 {_short(a.get('path'))}",
    "write_file": lambda a: f"写入 {_short(a.get('path'))}",
    "patch": lambda a: f"修改 {_short(a.get('path'))}" + ("（全部匹配）" if a.get("replace_all") else ""),
    "search_files": lambda a: f"搜索 {_short(a.get('pattern'))}",
    "shell": lambda a: f"执行 {_short(a.get('command'))}",
    "process": lambda a: f"{a.get('action') or ''} {a.get('pid') or ''}".strip(),
    "execute_code": lambda a: "执行代码" + ("（重置）" if a.get("reset") else ""),
    "session_search": lambda a: f"翻历史会话 {_short(a.get('query'))}",
    "skills_list": lambda a: "列技能",
    "skill_view": lambda a: f"读技能 {a.get('name')}" + (f"/{a.get('file')}" if a.get("file") else ""),
    "skill_manage": lambda a: f"技能 {a.get('action')} {a.get('name')}",
    "persona": lambda a: f"持久状态 {a.get('action')}（{a.get('target')}）",
    "todo": lambda a: "更新待办",
    "delegate_task": lambda a: f"派 {len(a.get('goals') or [])} 个子代理",
    "cronjob": lambda a: f"定时任务 {a.get('action')} {_short(a.get('name'))}".strip(),
    "clarify": lambda a: f"问用户 {_short(a.get('question'))}",
    "web_search": lambda a: f"搜索网页 {_short(a.get('query'))}",
    "web_extract": lambda a: f"抓网页 {_short(a.get('url'))}",
    "browser_dom": lambda a: f"读页面 {_short(a.get('url'))}",
}


def tool(name: str, args: dict) -> str:
    """[tool] 行：工具名 + 人话参数（读哪个文件、搜什么词、改哪个文件…）；没登记的取第一个字符串参数。"""
    fn = LABELS.get(name)

    if fn: return f"{name} {fn(args)}".strip()
    first = next((_short(v) for v in args.values() if isinstance(v, str) and v.strip()), "")
    return f"{name} {first}".strip()


def clip(text) -> str:
    """超长结果存文件：留头尾两截（报错、退出码在尾巴上），再给全文路径。"""
    s = str(text)
    limit = config.get("limits.tool_result_chars")

    if len(s) <= limit: return s
    config.ensure_dirs()
    n = next(_SPILL)  # 几个工具同一毫秒截断：计数器 + pid 保证文件名不撞
    f = config.OUT / f"spill_{int(time.time() * 1000)}_{os.getpid()}_{n}.txt"
    f.write_text(s, encoding="utf-8", newline="\n")

    for old in sorted(config.OUT.glob("spill_*.txt"))[:-100]:  # 只留最近 100 份
        try:
            old.unlink(missing_ok=True)
        except OSError:  # 别的实例正开着这份（Windows），留到下次清
            pass
    tail = min(limit * 3 // 10, 3000)  # 尾巴留三成、最多 3000 字：够看见最后的报错和 [exit N]
    shown = f.relative_to(config.ROOT) if f.is_relative_to(config.ROOT) else f  # paths.out 指到包外时（改过配置）照给绝对路径
    return f"{s[:limit - tail]}\n[截断：中间略过 {len(s) - limit} 字符，全文 {shown}]\n{s[-tail:]}"
