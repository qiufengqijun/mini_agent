"""命令行入口：参数解析与各入口分发。直接运行本文件即为命令行，在哪个目录跑都行：
python mini_agent/main.py --chat
自下而上分层：config → registry → llm / session / tools/* / mcp_client → context → loop → cron / weixin → main
"""

import argparse, json, os, sys, traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 直跑本文件时让 mini_agent 可 import

from mini_agent import config, context, cron, gate, llm, mcp_client, registry, session, weixin  # 必须加完 sys.path 之后
from mini_agent.loop import EMPTY, agent
from mini_agent.registry import specs
from mini_agent.ui import log, tool as tool_text, tty


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mini_agent", add_help=False, formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="mini_agent [query] [--chat] [--resume ID] [--cron] [--weixin] [--ping] [--tools] [--sessions] [--help]",
        epilog='例：\n  python mini_agent/main.py "算一下 2 的 20 次方"   单轮问答\n  python mini_agent/main.py --chat                  多轮交互')
    p._positionals.title = "参数"  # argparse 默认的标题是英文
    p._optionals.title = "开关"
    p.add_argument("--help", action="help", help="打印这份用法就退出")
    p.add_argument("query", nargs="?", help=argparse.SUPPRESS)  # usage 里已经写了问句位置，这里只占位
    p.add_argument("--chat", action="store_true", help="多轮交互（/new /resume <id> /sessions /exit）")
    p.add_argument("--resume", metavar="ID", help="续聊指定会话，形如 20261129_221655_6248；不带问句进多轮（同 /resume）")
    p.add_argument("--sessions", action="store_true", help="列出历史会话（id / 条数 / 工具 / model / 首句）")
    p.add_argument("--cron", action="store_true", help="常驻定时：每 10 秒扫 conf/jobs.json，输出追加到 out/<名字>.log")
    p.add_argument("--weixin", action="store_true", help="常驻个人微信：扫码后私信即对话（只收文字）")
    p.add_argument("--ping", action="store_true", help="验证模型通不通：通了打 OK，不通打错误信息")
    p.add_argument("--tools", action="store_true", help="列出全部工具与参数（内置 + MCP，带 * 的是必填）")
    return p


def _print_history(path) -> None:
    """按 chat 的回显格式把会话再打一遍；工具结果不打，只报工具名。"""
    prev_usage = None  # 上一轮最后一步的用量：in+out 就是这轮结束时的窗口大小
    parked = 0

    def flush_usage() -> None:
        nonlocal prev_usage

        if prev_usage:
            log(f"窗口 {prev_usage['in'] + prev_usage['out']} tok", label="history usage")
            prev_usage = None

    for _, _, r in session.lines(path):
        if session.archived(r):  # 压掉的原文不在上下文里，只数一下
            parked += 1
            continue
        if not session.live(r):  # 元信息 / system / 坏行
            continue
        role, text = r["role"], " ".join(str(r.get("content") or "").split())

        if text.startswith(context.SUMMARY_TAG): continue  # 摘要行是程序写的：头末尾是 user 时写成 assistant，重看才不会被当成模型的话
        if role == "assistant":
            if text:  # 先正文后工具：和 live 回显同序（模型先说话再要工具）
                log(text, label="history assistant")
            for c in r.get("tool_calls") or []:  # 重看时只报调了哪个工具、带什么参数，结果不重打
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                log(tool_text(c["function"]["name"], args if isinstance(args, dict) else {}), label="history tool")
            if r.get("usage"):  # 覆盖不累加：最后一步的 in 已含前面所有步，累加会把前缀重复算
                prev_usage = r["usage"]
        elif role == "user":
            flush_usage()
            if not context.real_user(r): continue  # 摘要行、收尾指令是程序以 user 身份插的，不是用户问的话
            log(text.split("<system-reminder>")[0].rstrip(), label="history user")  # 提醒和上限后缀只发给模型，重看只看问句
    flush_usage()  # 最后一轮后面没有 user 行，补一次

    if parked: log(f"另有 {parked} 条已压缩原文，存档在会话文件里", label="history")


def _session_file(sid: str):
    """找会话文件；打错 id 就打一句、返回 None。"""
    p, err = session.find(sid)

    if err: log(err)
    return p


def _chat_loop(resume=None, first: str | None = None) -> None:
    """多轮交互：状态只有一个 session_file，历史每轮都从文件读，不在内存里另存一份。"""

    def show(path, extra=""):
        log(f"会话文件: {path}{extra}")
    if resume:
        session_file = resume
        log(f"续聊模式：带回 {len(session.load(resume)[1])} 条消息（system 按当前 conf/ 重拼）")
    else:
        session_file = session.new_file()  # 整个交互会话 = 这一个文件；/new 才换
    log("chat 模式：/new 新会话  /resume <id> 续聊  /sessions 列会话  /exit 退出")
    show(session_file)

    if resume:  # 续聊：先把历史打一遍，再等新问题
        print()
        _print_history(resume)
    if first:  # --chat 带着问句进来：先当成第一轮，回显和管道入口一个样
        log(first, label="user")
    while True:
        try:
            if first:  # --chat 带着问句进来：第一轮先答它
                q, first = first, None
            else: q = _read_question()
        except (EOFError, KeyboardInterrupt):
            log("\n退出")
            return
        if not q: continue
        cmd, _, arg = q.partition(" ")

        if cmd == "/exit":
            log("\n退出")
            return
        if cmd == "/new":
            session_file = session.new_file()
            gate.clear()  # 新会话重新问：上一场批过的写、MCP 不再算数
            show(session_file)
        elif cmd == "/resume":
            if new := _session_file(arg):  # 打错的 id 只提示，仍留在原会话
                session_file = new
                gate.clear()  # 换了会话也跟着 /new 一样重新问：审批记的是「本会话」
                show(session_file, f"（带回 {len(session.load(session_file)[1])} 条消息）")
                _print_history(session_file)
        elif cmd == "/sessions": print(session.sessions_text())
        elif cmd.startswith("/"):  # 别把敲错的命令当问题发给模型
            log(f"(未知命令 {cmd}；可用: /new /resume <id> /sessions /exit)")
        else:
            try:
                agent(q, session_file=session_file, log=log)
            except KeyboardInterrupt:  # 正在调模型/跑工具时 Ctrl+C：留住已写下的记录，别抛栈
                log("\n(本轮已中断)")
            except Exception:  # 这一轮崩了别把整场会话带走：栈打全，接着等下一句
                log(traceback.format_exc() + "(这一轮崩了，会话已保存，接着聊)")


def _read_question() -> str:
    """读一行输入，返回去掉首尾空白的问句（空串表示敲了空行）。
    终端里先打 [user] 提示符等用户敲；管道进来没有终端回显，自己补打一行，
    日志里才看得到问的是什么。读到空、Ctrl+C 都抛给调用方收尾。
    """

    if tty():
        print("\n[user] ", end="", flush=True)  # 提示符走 stdout 并 flush，敲的字接在后面
        return input().strip()
    if sys.stdin is None:  # pythonw、<&- 关掉 stdin：没有下一行可读
        raise EOFError
    line = sys.stdin.readline()

    if not line: raise EOFError  # 读到空串才是没内容了；读到 "\n" 是敲了空行，返回空串继续
    q = line.strip()

    if q and not q.startswith("/"): log(q, label="user")
    return q


def _print_tools() -> None:
    for s in specs():
        f = s["function"]
        need = f["parameters"].get("required") or []
        params = ", ".join(f"{k}{'*' if k in need else ''}" for k in f["parameters"].get("properties") or {})
        print(f"{f['name']:<16} {f['description']}\n{'':<16} 参数: {params or '(无)'}")


def _no_approver_env() -> bool:
    """MINI_NO_APPROVER 的真假：子代理只传 "1"。写成 0/false 就是没开——bool("0") 是 True，别把开关当摆设。"""
    return os.environ.get("MINI_NO_APPROVER", "").strip().lower() not in ("", "0", "false", "no")


def main(argv=None) -> int:
    # pythonw 下这两个流是 None，filter 先跳过
    # 重定向到文件时 GBK 外的字会抛错，replace 换成问号；line_buffering 每行即刷
    for s in filter(None, (sys.stdout, sys.stderr)):
        s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    parser = _parser()
    a = parser.parse_args(argv)
    registry.APPROVER = not (_no_approver_env() or a.cron)  # 子代理带过来的、定时任务：没人点头，要审批的一律不发
    run = bool(a.query or a.chat or a.resume or a.cron or a.weixin)

    if not (run or a.tools or a.sessions or a.ping):
        parser.print_help()  # 什么都没选：先给用法，别去读凭据
        return 2
    config.ensure_dirs()  # 四个目录缺了就建（clip 存文件前也会补一次）

    if (run or a.tools) and registry.APPROVER:
        mcp_client.connect_all()  # 外部工具先挂上，--tools 和真跑看到的是同一份；只读入口反正不发 MCP，别白起进程
    if a.tools or a.sessions:
        _print_tools() if a.tools else print(session.sessions_text())
        return 0
    resume = _session_file(a.resume) if a.resume is not None else None

    if a.resume is not None and resume is None: return 1
    base, model = llm.setup()
    log(f"API: {base}  model: {model}")

    if a.ping:
        reply = llm.chat([{"role": "user", "content": "只回复两个字母: OK"}])["content"]
        print(reply)  # 原样打：失败时服务端原文要看得全
        return 0 if not reply.startswith("[API 失败]") else 1
    if a.cron:
        cron.loop_forever()
        return 0
    if a.weixin: return weixin.serve()

    if a.chat or (resume and not a.query):  # 不带问句的 --resume 就是 chat 里的 /resume：念一遍历史接着聊
        _chat_loop(resume, a.query)
        return 0
    log("单轮模式：跑完一句就退出")
    session_file = resume or session.new_file()
    log(f"会话文件: {session_file}")
    log(a.query, label="user")
    answer = agent(a.query, session_file=session_file, log=log)
    return 1 if answer.startswith("[API 失败]") or answer == EMPTY else 0  # 空回答也当失败：脚本里才知道这轮没拿到东西


if __name__ == "__main__": raise SystemExit(main())
