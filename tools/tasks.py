"""任务类工具：子代理（独立进程跑同一个包）、定时任务、向用户提问。"""

import json, os, shutil, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor

from .. import config, gate
from ..registry import tool
from ..ui import tty
from .shell import GROUP, _kill_tree

SUBAGENT_TIMEOUT = 900  # 单个子代理上限（秒）
CRON_EVERY = 3600  # cronjob 没写 every 时的周期（秒）
NO_STDIN = "非交互环境，无法提问。请按最合理假设继续，并在回答里标明假设。"  # 没人能答（管道喂的 chat、不是真终端）时说这句


def _strip_echo(out: str) -> str:
    """子代理 stdout 混着它自己的回显，只留正文。"""
    keep = [x.removeprefix("[assistant] ") for x in out.splitlines() if not x.startswith(("[user]", "[tool]", "[usage]", "[compact]"))]
    return "\n".join(keep).strip()


@tool("delegate_task", "派子代理并行干活（各自独立进程，只有读工具，最多 10 个同时跑）")
def delegate_task(goals: list, context: str = "") -> str:
    if not isinstance(goals, list) or not goals:  # 空列表会让 ThreadPoolExecutor(0) 抛；字符串/对象会被逐字符逐键 spawn
        return "ERROR goals 要是任务字符串数组"
    parent = config.ROOT.parent  # 包的上一级，子进程按它 import mini_agent
    sub = tempfile.mkdtemp(prefix="mini_sub_")  # 子代理的会话写这里：别混进用户的 /sessions，也别被 session_search 搜到
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(parent), os.environ.get("PYTHONPATH", "")))), "MINI_NO_APPROVER": "1", "MINI_SESSIONS": sub}  # 子代理没人点头：要审批的都不给

    def one(goal: str) -> str:
        prompt = f"背景：{context}\n\n任务：{goal}" if context else goal
        p = subprocess.Popen(
            [sys.executable, str(config.ROOT / "main.py"), "--", prompt], cwd=config.ROOT, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env, **GROUP)  # 子代理没人可问，别挂在终端上；-- 挡住以 - 开头的目标

        try:
            out, err = p.communicate(timeout=SUBAGENT_TIMEOUT)
        except subprocess.TimeoutExpired:
            _kill_tree(p)  # 只杀 main.py 会把它拉起的 MCP 服务器留下没人管，得连子树一起收
            p.wait(5)
            return f"(子任务超时 {SUBAGENT_TIMEOUT}s)"
        text = _strip_echo(out) or f"(空) {err}"

        if p.returncode and err.strip():  # 崩了时 stdout 可能只是半截回显：把 stderr 尾巴带上，别让主会话当成成功
            text += f"\n(子进程退出码 {p.returncode}) {err.strip()[-500:]}"
        return text
    try:
        with ThreadPoolExecutor(min(10, len(goals))) as pool:  # 同时最多 10 个子进程，多的排队
            outs = list(pool.map(one, goals))
    finally:
        shutil.rmtree(sub, ignore_errors=True)
    head, body = config.get("limits.preview_chars"), config.get("limits.tool_result_chars")
    return "\n\n".join(f"── 子任务{i + 1}: {str(g)[:head]}\n{str(o)[:body]}" for i, (g, o) in enumerate(zip(goals, outs)))


def _save_jobs(js: list[dict], reset: str = "") -> None:
    """回写任务表：last 只有 cron 进程会写，手里这份是几分钟前读的，中间它刚跑过就会被盖回去。
    所以除了 reset 那条（add 就是要它像没跑过），其余任务的 last 以盘上现值收口。"""
    fresh = {j.get("name"): j.get("last", "") for j in config.jobs()}
    config.jobs([j if j.get("name") == reset else {**j, "last": fresh.get(j.get("name"), j.get("last", ""))} for j in js])


@tool("cronjob", "定时任务：list/add/remove/run，配合 --cron 常驻")
def cronjob(action: str, name: str = "", every: int | None = None, prompt: str = "") -> str:
    js = config.jobs()

    if action == "list": return json.dumps(js, ensure_ascii=False) if js else "(无任务)"

    if not name:  # 其余三个都按名字找任务
        return "ERROR 需要 name"
    if action == "add":
        if not prompt: return "ERROR 需要 prompt"

        if any(c in name for c in '\\/:*?"<>|') or ".." in name:  # cron.py 拿 name 当 out/<name>.log 的文件名
            return f"ERROR name 只能是普通文件名：{name}"
        every = CRON_EVERY if every is None else every

        if every < 10: return "ERROR every 至少 10 秒（cron 每 10 秒查一次表）"
        rest = [j for j in js if j.get("name") != name]  # 同名视为改写，不留两份；jobs.json 手写坏的条目没有 name
        _save_jobs(rest + [{"name": name, "every": every, "prompt": prompt, "last": ""}], reset=name)  # last 空 = 从没跑过，下一个 tick 就跑
        return f"OK {name} every={every}s（按时触发要另开 python mini_agent/main.py --cron；想立刻跑一次用 action=run）"
    if action == "remove":
        left = [j for j in js if j.get("name") != name]
        _save_jobs(left)
        return f"OK removed {name}" if len(left) < len(js) else f"无任务 {name}，任务表没动"
    if action == "run":
        job = next((x for x in js if x.get("name") == name), None)

        if not job: return f"ERROR 无任务 {name}"
        if not str(job.get("prompt") or "").strip():  # 手写的 jobs.json 可能没这条：直接 run 会 KeyError
            return f"ERROR 任务 {name} 没有 prompt，先 add 一遍把任务写全"
        from ..cron import run_once  # 延迟导入：cron 顶层 import loop，loop 又 import 本包，顶层导入会成环
        answer = run_once(job["prompt"])
        return f"[{name}] {answer[:config.get('limits.tool_result_chars')]}"
    return f"ERROR action={action}（list/add/remove/run）"


@tool("clarify", "向用户提一个带选项的问题（终端 chat、微信里都能用）")
def clarify(question: str, choices: list | None = None) -> str:
    if choices is not None and not isinstance(choices, list):  # 字符串会被逐字符编号成选项
        return "ERROR choices 要是字符串数组"
    opts = [f"{i}) {c}" for i, c in enumerate(choices or [], 1)]
    body = "\n".join([question, *opts])

    if (ask := gate.ASK) is not None:  # 微信：发到手机，下一条消息就是答案
        return ask(body + ("\n回数字选一项，或直接回你的答案" if opts else ""), "提问")
    if not tty():  # --chat 的输入被管道接走时问了也没人答
        return NO_STDIN
    print(body, file=sys.stderr)  # 走 stderr：和 ui.log 的系统话一样，别混进 `> 答案.txt`

    try:
        return input("> ").strip()  # 原样回给模型：它自己传的 choices 就在历史里，序号对得上
    except EOFError:  # 管道/重定向时 input() 直接抛
        return NO_STDIN
