"""一个进程一个 OpenAI 兼容客户端：建一次、调一次，返回 assistant 消息。
工具表从 registry 取。请求失败不抛，把错误原文当成模型的话返回（开头是 [API 失败]、带 failed），
main 靠前缀决定退出码，loop 靠 failed 把这步换成一行占位收尾、让历史不断在工具结果上——调用方只认一种返回形状，不用写分支。
"""

from openai import NOT_GIVEN, OpenAI

from . import config
from .registry import specs

client = None  # setup() 建的客户端，一个进程只建一次
model = ""  # 当前模型名：拼 system prompt、写会话 meta 都用它


def setup() -> tuple[str, str]:
    """读 model 段建客户端，返回 (base_url, 模型名) 给启动横幅；密钥只在这里取一次。"""
    global client, model
    m = config.load()["model"]
    client = OpenAI(base_url=m["base_url"], api_key=m["api_key"], timeout=m["timeout"], max_retries=2)  # 5xx、断线由 SDK 退避重试两次
    model = m["default"]
    return m["base_url"], model


def chat(messages: list[dict], use_tools: bool = False) -> dict:
    """发一次请求，返回 assistant 消息：content、tool_calls、usage{in, out}。
    失败也返回同一种形状（content 以 [API 失败] 开头、failed 为 True），调用方不用写分支。
    """

    try:
        r = client.chat.completions.create(model=model, messages=messages, temperature=config.get("model.temperature"), tools=specs() if use_tools else NOT_GIVEN)
        m = r.choices[0].message
        usage = {"in": r.usage.prompt_tokens, "out": r.usage.completion_tokens}
    except Exception as e:  # 状态码、超时、断线、代理错误页都在这收口：抛出去会把整轮对话崩成 traceback
        return {"role": "assistant", "content": f"[API 失败] {e}", "tool_calls": None, "usage": {"in": 0, "out": 0}, "failed": True}
    calls = [c.model_dump() for c in m.tool_calls or []]  # SDK 对象转成 dict：存 jsonl、发回模型都只认这个形状
    return {"role": "assistant", "content": m.content or "", "tool_calls": calls or None, "usage": usage}
