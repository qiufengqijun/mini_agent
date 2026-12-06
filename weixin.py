"""个人微信：iLink Bot 长轮询。扫码登录 → 收私信 → 跑一轮 agent → 回文本。写、MCP 两类的审批也发到手机上等回复。

进程模型和 --chat 一样：agent 只在主线程跑（Ctrl+C 能中断正在跑的那轮），asyncio 事件循环扔在
后台线程专门收发——审批的答复要靠它送进来，不能让它跟 agent 抢主线程。
"""

import asyncio, json, queue, threading, time
from pathlib import Path

from wechatbot import WeChatBot

from . import config, gate, session
from .loop import agent
from .ui import log

_WAIT: dict[str, "_Wait"] = {}  # 微信号 → 正在等回复的那条审批；这个号的下一条消息就是答案
_LAST = ""  # 上一个说话的号：换号等于换会话，已批的类别不能跟着人走
_LOOP: asyncio.AbstractEventLoop | None = None  # 后台线程里那个循环，主线程发消息都投给它

CHATS = config.CONF / "weixin_chats.json"  # 微信号 → 当前会话与该号的会话列表
SESSION_COMMANDS = {"/new", "/sessions", "/resume"}
HELP = """微信助手帮助

/help  查看此菜单
/new  新建并切换会话
/sessions  列出本微信号的会话
/resume <ID>  切回指定会话

也可以直接发送文字，例如：
• 列出已安装的技能
• 查看当前待办
• 列出定时任务
• 查看已保存的笔记

收到工具审批时，回复 y 同意，回复 n 拒绝。"""


def _show(url: str) -> None:
    """二维码直接画在终端，手机对着屏幕扫。"""
    import qrcode

    print(f"\n用微信扫这个码：{url}", flush=True)

    qr = qrcode.QRCode()
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


def _fresh(seen: dict, key: str) -> bool:
    """msg_id 去重：微信会重投同一条，不去重就答两遍。"""
    now = time.time()

    for k in [k for k, t in seen.items() if now - t > 300]:  # msg_id 去重保留 5 分钟
        del seen[k]

    if key in seen:
        return False
    seen[key] = now
    return True


def _chat_state(chats: dict, user: str) -> dict:
    state = chats.get(user)
    if isinstance(state, str):  # 兼容旧版微信号到单个文件名的映射
        return {"active": state, "sessions": [state]}
    return state or {"active": "", "sessions": []}


def _set_session(chats: dict, user: str, filename: str, sessions: list[str]) -> Path:
    state = {"active": filename, "sessions": sessions}
    config.dump(CHATS, {"chats": {**chats, user: state}})
    chats[user] = state
    path = config.SESSIONS / filename
    log(f"会话文件: {path}")
    return path


def _session_for(chats: dict, user: str) -> Path:
    state = _chat_state(chats, user)
    if state["active"]:
        return config.SESSIONS / state["active"]
    filename = session.new_file().name
    return _set_session(chats, user, filename, [filename])


def _session_command(chats: dict, user: str, command: str, arg: str) -> str:
    state = _chat_state(chats, user)
    sessions = state["sessions"]
    if command == "/sessions":
        if not sessions:
            return "还没有会话。发送 /new 新建，或直接开始聊天。"
        rows = [f'{Path(name).stem}{"（当前）" if name == state["active"] else ""}'
                for name in reversed(sessions)]
        return "会话列表\n" + "\n".join(rows) + "\n\n发送 /resume <ID> 切换。"

    if command == "/new":
        filename = session.new_file().name
        sessions = [*sessions, filename]
    else:
        if not arg:
            return "用法：/resume <ID>。发送 /sessions 查看会话 ID。"
        filename = f"{arg}.jsonl"
        if filename not in sessions:
            return "找不到这个会话。发送 /sessions 查看本微信号的会话。"
    path = _set_session(chats, user, filename, sessions)
    gate.clear()
    return f"当前会话：{path.stem}"


def _send(bot: WeChatBot, user: str, text: str) -> None:
    """主线程发消息：投给后台循环，等它真发完再往下（顺序不能乱）。"""
    assert _LOOP is not None
    asyncio.run_coroutine_threadsafe(bot.send(user, text), _LOOP).result()


class _Wait:
    """一条已经发到手机上的问句：发出去、等这个号的下一条消息。"""

    def __init__(self) -> None:
        self.event, self.text = threading.Event(), ""


def _wait(bot: WeChatBot, user: str, body: str, tag: str) -> str:
    """发一条到手机，agent 停在这里，一直等到这个号回一条消息；回什么都原样返回。"""
    w = _WAIT[user] = _Wait()
    log(f"[{tag}] {body}")  # 手机上看到的那条，终端也留一份
    try:
        _send(bot, user, body)
        w.event.wait()  # 不回就一直等：这个号不开口，这轮就永远不往下走
        return w.text
    finally:
        _WAIT.pop(user, None)


def _answer(msg) -> bool:
    """这个号有等着的问句（审批或 clarify）就把这条当答案，返回 True；没有返回 False。"""
    if (w := _WAIT.get(msg.user_id)) is None:
        return False
    w.text = (msg.text or "").strip()
    w.event.set()
    return True


def _switch(user: str) -> None:
    """换号就清审批：A 放行的「写工具」不能连带给 B 用。"""
    global _LAST
    if user != _LAST:
        gate.clear()
        _LAST = user


def _handle(bot: WeChatBot, chats: dict, msg, seen: dict) -> None:
    """一条私信 = 一轮 agent。先认人、去重、过滤非文字，再跑；正文边跑边推给手机，终端同步打一份。"""
    user, mid = msg.user_id, str(msg.raw.get("message_id") or "")

    if user == bot.get_credentials().account_id:  # 自己发的：不接
        return

    if mid and not _fresh(seen, mid):
        return

    if msg.type != "text" or not (msg.text or "").strip():
        _send(bot, user, "（这边只认文字，图片/语音/文件先不支持）")
        return
    text = msg.text.strip()
    command, *args = text.split(maxsplit=1)
    if command in SESSION_COMMANDS:
        _send(bot, user, _session_command(chats, user, command, args[0] if args else ""))
        return

    quoted = (msg.quoted_message.text or "").strip() if msg.quoted_message else ""
    if quoted and quoted not in ("/help", HELP):
        text = f"[引用 {quoted}] {text}"
    _switch(user)
    path = _session_for(chats, user)  # 新号的第一条：会话文件先亮出来，再打问句
    log(text, label="user")  # 问答走 stdout、系统提示走 stderr
    sent: list[str] = []  # 已经推到手机上的正文，收尾时不重发

    def push(body: str, label: str | None = None) -> None:
        body = body.strip()

        if label != "assistant":  # tool/usage 只记终端，手机上不刷屏
            log(body, label=label)
            return
        log(body, label="assistant")  # 终端和手机各一份：手机上收结果，终端上看完整过程
        _send(bot, user, body)
        sent.append(body)  # 记在发成功之后：发失败还记一笔，末尾那句真回复就被当成重发了

    gate.ASK = lambda q, tag: _wait(bot, user, q, tag)  # 审批和提问都发到手机，等下一条消息；怎么解读由调用方定
    try:
        reply = agent(text, session_file=path, log=push).strip()
    except Exception as e:  # 这一条崩了也得回一句：不然对方干等到以为机器坏了
        reply = f"这条处理失败了：{type(e).__name__}: {e}"
    finally:
        gate.ASK = None

    if not sent or sent[-1] != reply:  # 末条已经随中间步骤发出去了就不重发
        log(reply, label="assistant")  # 崩在中间时这条只在这一句话里出现，终端也得看见
        _send(bot, user, reply)


async def _run(bot: WeChatBot) -> None:
    """后台线程的循环：先记下它（主线程发消息都投给它），再登录、长轮询到退出。"""
    global _LOOP
    _LOOP = asyncio.get_running_loop()
    creds = await bot.login()
    log(f"weixin 模式：已连 account_id={creds.account_id}，等待微信消息（Ctrl+C 退出）")
    await bot.start()


def serve() -> int:
    """常驻：没凭据先扫码 → 长轮询 → 每条消息跑一轮 → 回文本。Ctrl+C 退出。"""
    chats = json.loads(CHATS.read_text(encoding="utf-8"))["chats"] if CHATS.exists() else {}
    seen, inbox = {}, queue.Queue()
    seen_commands = {}
    boom: list[BaseException] = []  # 后台线程的异常，交给主线程原样抛（栈才打得完整、退出码才是 1）
    bot = WeChatBot(cred_path=str(config.CONF / "weixin_auth.json"), on_qr_url=_show, on_scanned=lambda: print("已扫码，在手机上点确认", flush=True), on_expired=lambda: print("二维码过期，换一张", flush=True))

    @bot.on_message
    async def _on(msg) -> None:
        if msg.user_id == bot.get_credentials().account_id:
            return
        text = (msg.text or "").strip() if msg.type == "text" else ""
        command = text.split(maxsplit=1)[0] if text else ""
        if text == "/help" or command in SESSION_COMMANDS:
            mid = str(msg.raw.get("message_id") or "")
            if mid and not _fresh(seen_commands, mid):
                return
            if text == "/help":
                await bot.reply(msg, HELP)
            elif msg.user_id in _WAIT:
                await bot.reply(msg, "请先回答当前的审批或提问，再管理会话。")
            else:
                inbox.put(msg)
            return
        if _answer(msg):  # 审批 / 提问的回复：叫醒主线程，别当新问题再跑一轮
            return
        inbox.put(msg)  # 先排队，主线程一条一条取：串行，不会交叉写同一个会话文件

    def io() -> None:
        """扫码/登录/长轮询都在这个线程的循环里。它挂了先塞 None（不然主线程在空队列上空转），栈原样抛出来。"""
        try:
            asyncio.run(_run(bot))
        except BaseException as e:  # 守护线程里抛栈会被解释器收尾截断，先存着
            boom.append(e)
            inbox.put(None)

    threading.Thread(target=io, daemon=True, name="weixin-io").start()

    try:
        while True:
            try:
                msg = inbox.get(timeout=0.2)  # 带超时：无超时的 C 等待在 Windows 上收不到 Ctrl+C
            except queue.Empty:
                continue
            if msg is None:  # 后台线程挂了：在主线程上原样抛（traceback + 退出码 1）——在后台线程里抛会被解释器收尾截成半个栈，主线程又会空转
                raise boom[0]
            try:
                _handle(bot, chats, msg, seen)
            except Exception as e:  # 收发一条失败不该带走整个 bot：记一句，接着等下一条
                log(f"这条消息没处理成：{type(e).__name__}: {e}")
    except KeyboardInterrupt:  # Ctrl+C 落在轮询、等审批、跑 agent 里都走这里
        log("\n退出")
    return 0
