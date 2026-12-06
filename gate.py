"""审批闸门：要审批的工具（名单由 registry 的 approve 标签定，默认要）第一次用要人点一次头，批过本会话不再问。
批一次是全局的：批了 write_file，shell 也不再问——记的是「本会话放行过」，不是按工具记。
谁来答：终端直接 input()；微信由 weixin 挂上 ASK（发一条消息，这个号的下一条文字才算答复，
命令和图片会回一句挡回去）。
子代理和定时任务不到这里——它们的工具表里只剩不要审批的工具（见 registry.APPROVER）。
开关在 conf/config.yaml 的 approval 段：mode 管问不问，noninteractive 管没人能答的入口放不放。
"""

import sys

from . import config
from .ui import tool as tool_label, tty

DENIED = "ERROR 用户本会话拒绝过要审批的工具，别再试；只做只读的活或把情况告诉用户"  # 拒绝过和刚拒绝都回这句：模型看到的是同一件事
_yes = False  # 本会话批过了：之后哪个工具要审批都不再问
_no = False  # 用户明确拒绝过：本会话不再问
YES = {"y", "yes", "是", "好", "行", "批准", "允许"}  # 终端和微信共用这一套肯定词
ASK = None  # 微信挂进来的提问器：ask(q, tag) -> 答复原文，None 是没答
NO_ASKER = "ERROR 当前入口没人能审批：{} 要有人点头才能做"  # 管道喂的 chat、pythonw、微信那边没挂 ASK


def _terminal(q: str, _tag: str = "审批") -> str | None:
    """终端里问一句；读不到输入（管道、关掉的 stdin）就是没答。_tag 只为和 ASK 同一套调用。"""
    print(f"{q} ", end="", flush=True, file=sys.stderr)

    try:
        return input()
    except (EOFError, OSError):
        print(file=sys.stderr)
        return None


def clear() -> None:
    """新会话开头调（chat 的 /new、微信换个号）：上一会话批过、拒过的都不算。"""
    global _yes, _no
    _yes = _no = False


def check(name: str, args: dict | None = None) -> str | None:
    """问一次；None = 放行，返回文本 = 拒绝（原样回给模型）。只有要审批的工具会进来。"""
    global _yes, _no

    if _yes: return None
    if _no: return DENIED
    mode = config.get("approval.mode")

    if mode == "deny": return "ERROR approval.mode = deny，要审批的工具一律拒绝"
    ask = ASK or (_terminal if tty() else None)  # 微信先挂上 ASK；终端只看 stdin 是不是真终端（管道喂的 chat 会把下一行当答案吃掉）

    if mode == "allow" or (ask is None and config.get("approval.noninteractive") == "allow"):
        _yes = True
        return None
    if ask is None: return NO_ASKER.format(name)
    shown = tool_label(name, args or {})  # 和 [tool] 行同一套人话参数：压平换行、截断加省略号，代码原文不进审批提示
    ans = ask(f"⚠ 本会话第一次用要审批的工具: {shown}\n放行后本会话不再问。要放行吗?（y 允许 / n 拒绝）", "审批")

    if ans is None:  # 没答（读不到输入、pythonw 没有 stdin）：不记拒绝，下一轮还能再问
        return NO_ASKER.format(name)
    if ans.strip().lower() in YES:
        _yes = True
        return None
    _no = True  # 空回车也算拒绝：本会话这类工具不再问，想改主意只能 /new
    return DENIED
