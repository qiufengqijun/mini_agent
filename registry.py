"""工具注册表：一个装饰器 + 一个分发器。名字、描述、JSON Schema 全从签名推导。"""

import inspect
from typing import get_args, get_origin, get_type_hints

from . import gate
from .ui import clip

_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}
APPROVER = True  # 当前入口有没有人点头：定时任务和子代理设 False，要审批的工具就不进 tools[]
_FUNCS: dict[str, object] = {}
_SPECS: dict[str, dict] = {}
_NEED: set[str] = set()  # 用之前要人点头的工具，就这一张名单
NO_APPROVER_MSG = "ERROR 当前入口（定时任务 / 子代理）没人能审批，要点头的工具都没发；把结论写回回答里，交给主会话去动手"


def tool(name: str, desc: str, approve: bool = True):
    """登记成模型可调用的工具。approve 就是说它要不要人点头：默认要，漏写最差也只是多问一次；
    只看不碰的（读文件、搜、联网查）写 approve=False。没人点头的入口（定时任务、子代理）不发要审批的工具。"""

    def register(fn):
        _FUNCS[name] = fn
        if approve: _NEED.add(name)
        _SPECS[name] = {"type": "function", "function": {"name": name, "description": desc, "parameters": _schema(fn)}}
        return fn
    return register


def _json_type(hint) -> str:
    """Python 注解 → JSON Schema 类型；Optional[X] / X|None 取 X。"""
    origin = get_origin(hint)

    if origin in (list, dict): return _TYPES[origin]
    args = [a for a in get_args(hint) if a is not type(None)]
    return _json_type(args[0]) if args else _TYPES.get(hint, "string")


def _schema(fn) -> dict:
    hints = get_type_hints(fn)
    props, required = {}, []

    for p in inspect.signature(fn).parameters.values():
        props[p.name] = {"type": _json_type(hints.get(p.name, str))}

        if p.default is inspect.Parameter.empty: required.append(p.name)
    return {"type": "object", "properties": props, "required": required}


def _visible(name: str) -> bool:
    if not APPROVER and name in _NEED:  # 没人点头就不发要审批的
        return False
    return True


def specs() -> list[dict]:
    return [s for n, s in _SPECS.items() if _visible(n)]


def funcs() -> dict[str, object]:
    return {n: f for n, f in _FUNCS.items() if _visible(n)}


def raw(name: str, desc: str, params: dict, fn) -> bool:
    """外部工具（MCP）：参数表由对方给，不推导；重名返回 False。外来的按要审批算：只读入口不发，用前问一次。"""

    if name in _FUNCS: return False
    _FUNCS[name] = fn
    _NEED.add(name)
    _SPECS[name] = {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}
    return True


def call(name: str, args: dict | None) -> str:
    """工具出口：过审批、调用、出错。异常都变成一行 ERROR 回给模型；SystemExit 例外，它会带走进程。"""

    try:
        fn = _FUNCS.get(name)

        if fn is None: return f"ERROR 未知工具 {name}，可用: {', '.join(n for n in _FUNCS if _visible(n))}"

        if not _visible(name):  # 模型翻到了被摘掉的工具：说一句为什么没有，别当未知工具
            return NO_APPROVER_MSG
        kwargs = args or {}

        if name in _NEED and (refused := gate.check(name, kwargs)): return refused
        out = fn(**kwargs)  # 参数类型不校正：模型给错的类型让它自己看见 TypeError
        return clip("" if out is None else str(out))
    except Exception as e:
        return f"ERROR {type(e).__name__}: {e}"
