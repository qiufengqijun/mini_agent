"""执行工具：shell（前台/后台）、process（管后台进程）、execute_code。"""

import json, os, queue, shutil, signal, subprocess, sys, threading, time
from itertools import count
from pathlib import Path

from .. import config
from ..registry import tool
from .files import _path

TIMEOUT = 120  # shell 默认超时（秒）
PROCESS_TIMEOUT = 60  # process 等结果默认超时（秒）
KILL_GRACE = 5  # 杀完之后收尾的上限（秒）：孙子进程赖着不退，也不能再陪它等
LOG_FLUSH = 1.0  # 等日志写出来的上限（秒）：子进程刚退出时文件往往还是空的
GROUP = {} if os.name == "nt" else {"start_new_session": True}  # POSIX 要单独起一组，kill 整组时才不会打到自己
PROCS: dict[int, tuple] = {}  # pid -> (进程, 日志文件, 打开的文件)
WORKER: subprocess.Popen | None = None  # execute_code 的常驻工作进程：脚本怎么改都只改到它自己那份模块
WORKER_Q: queue.Queue | None = None  # 当前这一代工作进程的输出行；换进程就换队列，上一代的收尾线程写不进新一代
SEQ = count(1)  # 后台日志序号：同一毫秒并发起两个进程也不会撞名
# 优先 Git/MSYS bash：PATH 里的 bash.EXE 常是 WSL 启动器，跑不了 C:\ 路径
BASH = next((c for c in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe", shutil.which("bash")) if c and Path(c).exists() and "windowsapps" not in c.lower()), None)


def _sh(cmd: str):
    return [BASH, "-c", cmd] if BASH else cmd


def _dec(b: bytes) -> str:
    """逐行试码表：一行里混了坏字节只影响那一行，别把整段中文都按 gbk 解成乱码。"""
    out = []

    for line in b.split(b"\n"):
        try:
            out.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            out.append(line.decode("gbk", "replace"))
    return "\n".join(out)


def _tail(log, n: int) -> str:
    """日志尾巴 n 行：只读末尾 256KB，日志涨到几百兆也不会把整个进程拖住；文件被别的实例轮掉就当空。"""

    if n <= 0: return ""

    try:
        with log.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - 256_000))
            data = fp.read()
    except OSError:
        return ""
    if size > 256_000:  # 从字节中间截的：先丢到下一个换行，剩下都是整行，码表才试得准
        data = data.split(b"\n", 1)[-1]
    return "\n".join(_dec(data).splitlines()[-n:])


def _kill_tree(p: subprocess.Popen) -> None:
    """超时只杀直接子进程不够：更深的那层还占着输出，收尾会永远等不到头。"""

    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        return
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:  # 整组没了不代表子进程没了：它可能自己另起一组，直接子进程还得杀
        if p.poll() is None:
            p.kill()


@tool("shell", "跑 shell（git-bash）。background=true 起后台进程；前台没有键盘输入，交互式命令会立刻 EOF。本会话第一次调用要人审批")
def shell(command: str, timeout: int | None = None, workdir: str | None = None,
          background: bool = False) -> str:
    cwd = str(_path(workdir)) if workdir else str(config.ROOT)

    if background:
        logf = config.OUT / f"proc_{int(time.time() * 1000)}_{next(SEQ)}.log"

        for old in sorted(config.OUT.glob("proc_*.log"))[:-50]:  # 只留最近 50 份
            if old in {v[1] for v in PROCS.values()}:  # 本进程还在写
                continue
            try:  # 别的实例可能开着同一个日志（Windows 不给删），删不掉就留着
                old.unlink()
            except OSError:
                pass
        for dead, _, old_fh in PROCS.values():  # 跑完的后台进程没人关文件，起新的顺手收掉，别攒着
            if dead.poll() is not None and not old_fh.closed: old_fh.close()
        fh = logf.open("wb")

        try:
            p = subprocess.Popen(_sh(command), cwd=cwd, shell=not BASH, stdin=subprocess.PIPE, stdout=fh, stderr=subprocess.STDOUT, **GROUP)  # 单独起一组：process kill 杀的是整棵树，不是 shell 一个壳
        except Exception:  # 起不来（workdir 写错等）别留下空日志和开着的文件
            fh.close()
            logf.unlink(missing_ok=True)
            raise
        PROCS[p.pid] = (p, logf, fh)
        return f"started pid={p.pid} log={logf.relative_to(config.ROOT)}（输出在 log 里，读它用 process action=log）"
    p = subprocess.Popen(_sh(command), shell=not BASH, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **GROUP)  # 没人守着键盘：交互命令读不到输入，直接结束，别挂在这儿

    try:
        out, _ = p.communicate(timeout=timeout or TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill_tree(p)

        try:
            out, _ = p.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            out = b""
        return _dec(out or b"") + f"\n[超时 {timeout or TIMEOUT}s 未结束；长任务请用 background=true]"
    return _dec(out) + f"\n[exit {p.returncode}]"


@tool("process", "管后台进程：list/poll/log/kill/wait/write")
def process(action: str, pid: int | None = None, lines: int | None = None,
            data: str | None = None, timeout: int | None = None) -> str:
    if action == "list":
        return "\n".join(f"pid={k} running={v[0].poll() is None} log={v[1].relative_to(config.ROOT)}" for k, v in PROCS.items()) or "(无后台进程)"
    lines = lines if lines is not None else config.get("limits.process_lines")
    timeout = timeout if timeout is not None else PROCESS_TIMEOUT

    if pid not in PROCS: return f"ERROR 未知 pid={pid}（先 process(action='list')）"
    p, logf, fh = PROCS[pid]

    if action == "log": return _tail(logf, lines)

    if action == "poll":
        code = p.poll()

        if code is not None: fh.close()
        return f"running={code is None} returncode={code}\n" + _tail(logf, lines)
    if action == "kill":
        if p.poll() is not None:  # 早自己退了：没东西可杀，别回 killed
            fh.close()
            return f"pid={pid} 已自己退出（exit={p.returncode}），没东西可杀"
        _kill_tree(p)
        fh.close()
        return f"killed pid={pid}"
    if action == "write":
        if p.poll() is not None: return f"ERROR pid={pid} 已退出（exit={p.returncode}），灌不进去了"

        try:  # 刚死、还没被 poll 看到时管道已经断了
            p.stdin.write((data or "").encode("utf-8"))
            p.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            return f"ERROR pid={pid} 的输入管道断了（先 process action=poll 看它还在不在）"
        return "written"
    if action != "wait": return f"ERROR action={action}（list/poll/log/kill/wait/write）"

    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"仍在运行（已等 {timeout}s）\n" + _tail(logf, lines)
    deadline = time.time() + LOG_FLUSH

    while time.time() < deadline:  # 等日志写出来：文件被别的实例轮掉就不用等
        try:
            if logf.stat().st_size: break
        except OSError:
            break
        time.sleep(0.05)
    fh.close()
    return f"exit={p.returncode}\n" + _tail(logf, lines)


def _pump(out, q: queue.Queue) -> None:
    """把工作进程的标准输出搬进它自己那代队列：主线程只等 queue，卡住时还能超时收场。"""

    for line in out: q.put(line)
    q.put("")  # 读到空：工作进程没了


def _worker() -> subprocess.Popen:
    """常驻工作进程：没起或已被脚本弄死就重起一个（变量跟着清空）。"""
    global WORKER, WORKER_Q

    if WORKER is None or WORKER.poll() is not None:
        WORKER = subprocess.Popen(
            [sys.executable, "-u", "-m", "mini_agent.pyworker"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env={**os.environ, "PYTHONPATH": str(config.ROOT.parent)}, **GROUP)  # 单独起一组：超时时 _kill_tree 才杀得掉整棵
        WORKER_Q = queue.Queue()
        threading.Thread(target=_pump, args=(WORKER.stdout, WORKER_Q), daemon=True).start()
    return WORKER


@tool("execute_code", "跑一段 Python，变量跨调用保留，内置工具函数都可用（用 print 输出）")
def execute_code(code: str, reset: bool = False) -> str:
    global WORKER
    p = _worker()
    q = WORKER_Q

    try:
        p.stdin.write(json.dumps({"code": code, "reset": reset}, ensure_ascii=False) + "\n")
        p.stdin.flush()
    except (BrokenPipeError, OSError):
        WORKER = None
        return "ERROR 工作进程已经不在了，下一次调用重起，变量已清空"
    try:
        line = q.get(timeout=TIMEOUT)
    except queue.Empty:  # 死循环：杀掉工作进程，别让整个 agent 跟着卡死
        _kill_tree(p)
        WORKER = None
        return f"ERROR 跑了 {TIMEOUT}s 没结束，工作进程已杀掉、变量清空（长任务用 shell background=true）"
    if not line:  # 工作进程被脚本弄死了：清掉记录，下次调用重起
        WORKER = None
        return "ERROR 工作进程退出了（可能 os._exit 或崩了），下次调用重起，变量已清空"
    r = json.loads(line)
    return f"ERROR {r['err']}\n{r['out']}".rstrip() if "err" in r else (r["out"] or "(无输出；用 print 输出结果)")
