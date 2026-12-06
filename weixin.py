"""个人微信：扫码登录，一直等新消息 → 收私信 → 跑一轮 agent → 回文本。写、MCP 的审批也发到手机上等回复。
进程模型和 --chat 一样：agent 只在主线程跑（Ctrl+C 能中断正在跑的那轮），asyncio 事件循环扔在
后台线程专门收发——审批的答复要靠它送进来，不能让它跟 agent 抢主线程。
"""

import asyncio, json, queue, threading, time, traceback
from pathlib import Path

from wechatbot import WeChatBot

from . import config, gate, session
from .loop import agent
from .ui import log

_WAIT: dict[str, list] = {}  # 微信号 → [Event, 回复文本]；这个号的下一条文字才是答案，命令和图片不算
_LOOP: asyncio.AbstractEventLoop | None = None  # 后台线程里那个循环，主线程发消息都投给它
CHATS = config.CONF / "weixin_chats.json"  # 微信号 → 会话文件名，保证同一个人接着聊还是同一个文件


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

    for k in [k for k, t in seen.items() if now - t > 300]:  # msg_id 去重保留 5 分钟（服务端没给 message_id 就不去重）
        del seen[k]
    if key in seen: return False
    seen[key] = now
    return True


def _session_for(chats: dict, user: str) -> Path:
    """一个微信号固定一个会话文件，接着问才有上文。"""
    if user not in chats:  # 光看 exists() 会在第一条消息存盘前重复发新名字
        chats[user] = session.new_file().name
        config.dump(CHATS, {"chats": chats})  # 新对应关系立刻存盘，进程挂了下次还能接上
        log(f"会话文件: {config.SESSIONS / chats[user]}")
    return config.SESSIONS / chats[user]


def _send(bot: WeChatBot, user: str, text: str) -> None:
    """主线程发消息：投给后台循环，等它真发完再往下（顺序不能乱）。"""
    assert _LOOP is not None
    asyncio.run_coroutine_threadsafe(bot.send(user, text), _LOOP).result()


def _reply(bot: WeChatBot, user: str, text: str) -> None:
    """命令回执：手机发什么，终端就原样记什么——手机里换过会话、敲错命令，事后翻日志一个字不差。"""
    log(f"[回执] {text}")  # 走 stderr：不进答案正文，`> answer.txt` 收不到它
    _send(bot, user, text)


def _wait(bot: WeChatBot, user: str, body: str, tag: str) -> str:
    """发一条到手机，agent 停在这儿，等这个号回一条文字（命令、图片不算）；不回就一直等，回了原样给回去。"""
    slot = _WAIT[user] = [threading.Event(), ""]
    log(f"[{tag}] {body}")  # 手机上看到的那条，终端也留一份

    try:
        _send(bot, user, body)
        slot[0].wait()  # 不回就一直等：这个号不开口，这轮就永远不往下走
        return slot[1]
    finally:
        _WAIT.pop(user, None)


def _answering(msg) -> bool:
    """有等着的问句时，算不算答案：只认文字、且不是命令。图片、命令这类叫不醒主线程，也不算答复。"""
    if (slot := _WAIT.get(msg.user_id)) is None: return False
    text = (msg.text or "").strip() if msg.type == "text" else ""

    if not text or text.startswith("/"): return False  # 空话、命令：还在等，别当答案把等待点掉
    slot[1] = text
    slot[0].set()
    return True


async def _on_message(bot: WeChatBot, inbox: queue.Queue, msg) -> None:
    """后台线程收到一条：有等着的问句就只认答案，别的挡下并回一句；否则排队给主线程。"""
    if msg.user_id in _WAIT:  # 等审批/提问的时候，命令和图片不能把等待点掉，也不能喂给模型
        if _answering(msg):
            return  # 叫醒主线程，别当新问题再跑一轮
        log(f"[等答复] {msg.user_id} 发来 {msg.type}，不是答复，挡下")
        await bot.send(msg.user_id, "正在等上一条问句的答复：先回 y 或 n（提问就回答案）；命令和图片等这轮完了再发")  # 这行本身就在收消息的循环里，只能直接发；走 _send 会回过头等这个循环，卡死
        return
    inbox.put(msg)  # 先排队，主线程一条一条取：串行，不会交叉写同一个会话文件


def _handle(bot: WeChatBot, chats: dict, msg, seen: dict) -> None:
    """一条私信 = 一轮 agent。先认人、去重、过滤非文字，再跑；正文边跑边推给手机，终端同步打一份。"""
    user, mid = msg.user_id, str(msg.raw.get("message_id") or "")

    if user == bot.get_credentials().account_id:  # 自己发的：不接
        return
    if mid and not _fresh(seen, mid): return

    if msg.type != "text" or not (msg.text or "").strip():
        _reply(bot, user, "（这边只认文字，图片/语音/文件先不支持）")
        return
    text = msg.text.strip()

    if msg.quoted_message and msg.quoted_message.text:  # 引用要带上被引的原文，否则"[引用]"三个字等于没说
        text = f"[引用 {msg.quoted_message.text}] {text}"
    if text.startswith("/"):  # 命令：别当问题发给模型（终端 chat 那套去掉 /exit）
        cmd, _, arg = text.partition(" ")

        if cmd == "/new":
            chats[user] = session.new_file().name
            config.dump(CHATS, {"chats": chats})  # 立刻存盘：进程重启还接得上
            gate.clear()  # 新会话重新问：上一场批过的写、MCP 不再算数
            _reply(bot, user, f"新会话: {chats[user]}")
        elif cmd == "/resume":
            p, err = session.find(arg) if arg.strip() else (None, "/resume <id>：先用 /sessions 看 id（也可以从文件名整段复制）")

            if err: _reply(bot, user, err)
            else:
                chats[user] = p.name
                config.dump(CHATS, {"chats": chats})
                gate.clear()  # 换了会话也跟着 /new 一样重新问：审批记的是「本会话」
                _reply(bot, user, f"续聊: {p.name}（带回 {len(session.load(p)[1])} 条消息）")
        elif cmd == "/sessions":
            _reply(bot, user, session.sessions_text())
        else:
            _reply(bot, user, f"(未知命令 {cmd}；可用: /new /resume <id> /sessions)")
        return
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
        sent.append(body)  # 发成功才记：先记后发的话，发失败也会留一笔，末尾那句真回复就被当成重发了
    gate.ASK = lambda q, tag: _wait(bot, user, q, tag)  # 审批和提问都发到手机，等下一条消息；怎么解读由调用方定

    try:
        reply = agent(text, session_file=path, log=push).strip()
    except Exception as e:  # 这一条崩了也得回一句：不然对方干等到以为机器坏了
        log(traceback.format_exc().rstrip())  # 完整栈只进终端：手机上那一句说不清崩在哪
        reply = f"这条处理失败了：{type(e).__name__}: {e}"
    finally:
        gate.ASK = None
    if not sent or sent[-1] != reply:  # 末条已经随中间步骤发出去了就不重发
        log(reply, label="assistant")  # 崩了也得回一句：手机收这句人话，终端也留一份
        _send(bot, user, reply)


async def _run(bot: WeChatBot) -> None:
    """后台线程的循环：先记下它（别处发消息都投给它），再登录、一直收到退出。"""
    global _LOOP
    _LOOP = asyncio.get_running_loop()
    creds = await bot.login()
    log(f"weixin 模式：已连 account_id={creds.account_id}，等待微信消息（Ctrl+C 退出）")
    await bot.start()


def serve() -> int:
    """常驻：没凭据先扫码 → 一直等消息 → 每条跑一轮 → 回文本。Ctrl+C 退出。"""
    chats = json.loads(CHATS.read_text(encoding="utf-8"))["chats"] if CHATS.exists() else {}  # 微信号 → 会话文件名；没聊过就是空 dict
    seen, inbox = {}, queue.Queue()
    boom: list[BaseException] = []  # 后台线程的异常，交给主线程原样抛（栈才打得完整、退出码才是 1）
    bot = WeChatBot(cred_path=str(config.CONF / "weixin_auth.json"), on_qr_url=_show, on_scanned=lambda: print("已扫码，在手机上点确认", flush=True), on_expired=lambda: print("二维码过期，换一张", flush=True))

    @bot.on_message
    async def _on(msg) -> None:
        await _on_message(bot, inbox, msg)

    def io() -> None:
        """扫码、登录、等消息都在这个线程里。它挂了先塞个 None（不然主线程空等下一条），栈拿到主线程再抛。"""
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
            if msg is None:  # 后台线程挂了：拿到主线程上再抛，退出码 1。直接在后台抛，栈会被截掉半截
                raise boom[0]
            try:
                _handle(bot, chats, msg, seen)
            except Exception as e:  # 这条失败别带走整个 bot（SystemExit 除外）：记一句，接着等下一条
                log(f"这条消息没处理成：{type(e).__name__}: {e}")
    except KeyboardInterrupt:  # Ctrl+C 落在等消息、等审批、跑 agent 里都到这儿
        log("\n退出")
    return 0
