"""execute_code 的工作进程：stdin 一行一条 JSON（code / reset），跑完往 stdout 回一行 JSON（out / err）。
单独开进程只为隔离：脚本里写 llm.chat = ...、config.get = ... 这类改法只改到工作进程自己那份模块，
碰不到 agent 的循环、会话和配置。变量留在 NS 里跨调用保留，reset 才清。
"""

import io, json, os, traceback
from contextlib import redirect_stdout

from . import tools  # noqa: F401  换新进程后工具没注册过，import 才有表
from .registry import funcs  # 取当前可见的工具（没人点头的入口里明显少一批）

NS: dict = {}


def _proto():
    """协议走 dup 出来的 fd：之后 exec 里的裸 fd 打印、input() 碰不到这条管道。"""
    fin = os.fdopen(os.dup(0), "r", encoding="utf-8")
    fout = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    return fin, fout


def main() -> None:
    fin, fout = _proto()

    for line in fin:
        req = json.loads(line)

        if req.get("reset"): NS.clear()
        NS["__name__"] = "__mini__"  # exec 的 globals 里要有这个键
        NS.update(funcs())
        buf, reply = io.StringIO(), {}

        try:
            with redirect_stdout(buf):
                exec(req["code"], NS)
        except BaseException as e:  # SystemExit / KeyboardInterrupt 也只是这一段的错，别把工作进程带走
            reply["err"] = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
        reply["out"] = buf.getvalue()
        fout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        fout.flush()


if __name__ == "__main__": main()
