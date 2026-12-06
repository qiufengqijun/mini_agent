"""MCP 客户端：用官方 mcp SDK 的 Client，把 conf/mcp.json 里的 stdio 服务器接成工具。
工具名 mcp_<服务器>_<工具>，参数直接用服务器给的 input_schema。
Client 是 async 的：一个后台线程跑事件循环，同步侧用 run_coroutine_threadsafe 调。
    {"servers": {"time": {"command": "uvx", "args": ["mcp-server-time"]}}}
"""

import asyncio, atexit, concurrent.futures, json, os, threading
from contextlib import AsyncExitStack

from mcp import Client
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

from . import config, registry
from .ui import log

CALL_TIMEOUT = 120  # 单次工具调用超时（秒）
START_TIMEOUT = 120  # 等所有服务器拉起并注册完的上限（秒）
_CLIENTS: dict[str, Client] = {}
_LOOP = None  # 后台线程里收消息的循环：别处要发消息就投进去
_TASK = None  # _serve() 那个永不返回的任务；关闭时 cancel 它，子进程才被收掉
_THREAD = None
_ERR = open(os.devnull, "w", encoding="utf-8")  # 服务器自己的日志别混进 mini_agent 的输出


async def _serve(ready: concurrent.futures.Future, cfgs: dict) -> None:
    """所有服务器挂在一张 AsyncExitStack 上，被 cancel 时逐个关子进程。"""
    global _LOOP, _TASK
    _LOOP, _TASK = asyncio.get_running_loop(), asyncio.current_task()
    async with AsyncExitStack() as stack:
        found = {}

        for name, cfg in cfgs.items():
            try:  # 一个服务器起不来只跳过它：外部工具是可选的，不能把整个 CLI 拖下水
                env = get_default_environment()
                env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
                params = StdioServerParameters(command=str(cfg["command"]), args=[str(a) for a in cfg.get("args") or []], env=env)
                client = await stack.enter_async_context(Client(stdio_client(params, _ERR)))
                _CLIENTS[name] = client
                tools, cursor = [], None

                while True:  # 工具清单按 next_cursor 翻页收齐
                    page = await client.list_tools(cursor=cursor)
                    tools += page.tools
                    cursor = page.next_cursor

                    if not cursor: break
                found[name] = tools
            except Exception as e:
                log(f"[mcp] {name} 起不来，跳过：{type(e).__name__}: {e}")
        ready.set_result(found)
        await asyncio.Event().wait()


def _call(server: str, tool: str, args: dict) -> str:
    """content 只取文本块；isError 原样变成 ERROR 行。"""
    fut = asyncio.run_coroutine_threadsafe(_CLIENTS[server].call_tool(tool, args, read_timeout_seconds=CALL_TIMEOUT), _LOOP)

    try:
        res = fut.result(CALL_TIMEOUT + 5)
    except Exception as e:  # 外部进程：超时/退出/协议错都该让模型看见
        fut.cancel()  # 不等它自己结束：挂住的活一直占着那条服务器连接
        return f"ERROR {server}/{tool}: {type(e).__name__}: {e}"
    text = "\n".join(c.text for c in res.content if c.type == "text").strip()

    if res.is_error: return "ERROR " + (text or "服务器报错但没给文字")
    return text or "(服务器只回了非文本内容)"


def _bind(server: str, tool) -> None:
    name = f"mcp_{server}_{tool.name}"
    desc = (tool.description or "").strip()[:config.get("limits.mcp_desc_chars")]

    if not registry.raw(name, desc or f"MCP 工具（服务器 {server}）", tool.input_schema or {}, lambda **kw: _call(server, tool.name, kw)):
        raise ValueError(f"MCP 工具名撞了: {name}")


def connect_all() -> None:
    """拉起 conf/mcp.json 里的服务器并注册工具；没配就什么都不起，接不上就打一行，核心工具照跑。"""
    global _THREAD

    try:
        path = config.CONF / "mcp.json"  # 文件不在就当没配；json 写坏了也只打一行，内置工具照样能用
        cfgs = json.loads(path.read_text(encoding="utf-8"))["servers"] if path.exists() else {}
    except Exception as e:
        log(f"[mcp] conf/mcp.json 读不了，跳过外部工具：{type(e).__name__}: {e}")
        return
    if not cfgs: return
    ready: concurrent.futures.Future = concurrent.futures.Future()

    def boot():  # 起不来要抛给 connect_all，别让主线程干等
        try:
            asyncio.run(_serve(ready, cfgs))
        except BaseException as e:
            if not ready.done(): ready.set_exception(e)
    _THREAD = threading.Thread(target=boot, daemon=True)
    _THREAD.start()
    done, _ = concurrent.futures.wait([ready], timeout=START_TIMEOUT)

    try:
        if not done: raise TimeoutError(f"等 {START_TIMEOUT}s 没起来")

        for server, tools in ready.result().items():
            for tool in tools:
                try:  # 一个名字撞了只丢它自己，别把后面服务器的工具一起扔掉
                    _bind(server, tool)
                except Exception as e:
                    log(f"[mcp] {server}/{tool.name} 没挂上：{type(e).__name__}: {e}")
    except Exception as e:
        log(f"[mcp] 外部工具没接上，先用内置的：{type(e).__name__}: {e}")
        _stop()  # 等超时的线程还在跑：把起来的子进程收掉，别留没人管的
        return
    atexit.register(shutdown)


def _stop() -> None:
    """cancel 后台那个永不返回的 _serve：AsyncExitStack 才会逐个关掉服务器子进程。"""

    if _LOOP is None or _LOOP.is_closed() or _TASK is None: return
    _LOOP.call_soon_threadsafe(_TASK.cancel)


def shutdown() -> None:
    _stop()

    if _THREAD is not None: _THREAD.join(5)
