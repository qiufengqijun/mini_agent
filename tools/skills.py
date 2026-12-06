"""技能：skills/<名字>/SKILL.md，文件开头是说明块的文档，模型要用才读；也能自己写一条。"""

import re, shutil
from pathlib import Path

from .. import config
from ..registry import tool


def _all() -> dict:
    return {d.name: d for d in config.SKILLS.iterdir() if (d / "SKILL.md").exists()}


def _desc(text: str) -> str:
    """取开头说明块里的 description（整行原样）；没有就退回正文第一行（跳过 --- 和 key: 那种行）。"""
    m = re.search(r"(?m)^description:\s*(.+)$", text)

    if m: return m.group(1).strip()
    return next((x.strip().lstrip("#").strip() for x in text.splitlines() if x.strip() and x.strip() != "---" and not re.match(r"\w+:", x.strip())), "")


def _files(d: Path) -> list[str]:
    return [x.name for x in d.rglob("*") if x.is_file()]


def _lines() -> str:
    """每个技能一行「- 名字: 描述」；skills_list 与 system prompt 索引共用。"""
    return "\n".join(f"- {n}: {_desc((d / 'SKILL.md').read_text(encoding='utf-8', errors='replace'))}" for n, d in sorted(_all().items()))


def _dir(name: str) -> Path:
    """名字必须直接落在 skills/ 下：带分隔符或 .. 时 delete 会把整个工作根删掉。"""

    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}", name or ""):
        raise ValueError(f"技能名不合法 {name!r}（字母数字或 _ 开头，之后可带 . -，最多 64 字符）")
    return config.SKILLS / name


def _child(d: Path, file: str) -> Path:
    p = (d / file).resolve()

    if d.resolve() not in p.parents: raise ValueError(f"file 必须在技能目录内: {file}")
    return p


@tool("skills_list", "列出本机技能（skills/<名字>/SKILL.md）", approve=False)
def skills_list() -> str:
    return _lines() or f"(空) 在 {config.SKILLS} 下建 <名字>/SKILL.md 即可，格式见 skill_manage"


def count() -> int:
    """几个技能；超过 limits.skills 时 hints() 每轮都会提醒模型删掉不用的。"""
    return len(_all())


def index() -> str:
    """技能索引，注入 system prompt：只放名字+描述，正文由 skill_view 按需读。"""
    body = _lines()

    if not body: return ""
    return ("## 技能\n动手前先扫一遍；命中或部分相关就必须 skill_view(name) 读正文再照它做——多读一点，好过漏掉关键步骤、坑或现成流程。\n<available_skills>\n" + body + "\n</available_skills>\n只有确实都不相关才不加载技能。")


@tool("skill_view", "读某个技能正文或附带文件", approve=False)
def skill_view(name: str, file: str | None = None) -> str:
    sk = _all()
    d = sk.get(name)

    if not d: return f"ERROR 无此技能 {name}（现有: {', '.join(sk) or '无'}）"
    p = _child(d, file) if file else d / "SKILL.md"

    if not p.is_file(): return f"ERROR {name} 无文件 {file}（有: {_files(d)}）"
    return p.read_text(encoding="utf-8", errors="replace")  # 正文整篇给，不裁剪


@tool("skill_manage", "技能增改删：create/patch/write_file/delete")
def skill_manage(action: str, name: str, content: str = "", old_string: str = "", new_string: str = "", file: str = "SKILL.md") -> str:
    d = _dir(name)

    if action == "create":
        if d.exists(): return f"ERROR 技能已存在: {name}（改内容用 action=write_file 或 patch）"
        d.mkdir(parents=True)
        desc = _desc(content) or name  # 描述取正文第一行（行首 # 去掉，不然索引里挂着「# 标题」）
        body = content if content.startswith("---") else f"---\nname: {name}\ndescription: {desc[:config.get('limits.skill_desc_chars')]}\n---\n\n" + content
        (d / "SKILL.md").write_text(body, encoding="utf-8", newline="\n")
        return f"OK created {name}/SKILL.md"
    if not d.exists(): return f"ERROR 技能不存在 {name}"

    if action == "patch":
        p = _child(d, file)

        if not p.exists(): return f"ERROR {name} 无文件 {file}（有: {_files(d)}）"
        s = p.read_text(encoding="utf-8", errors="replace")

        if not old_string: return "ERROR old_string 不能为空（空串会插到文件开头）"
        n = s.count(old_string)

        if not n: return "ERROR old_string 未命中"

        if n > 1:  # 不唯一就不动手：让模型加长 old_string
            return f"ERROR matched={n}（不唯一，把 old_string 加长到只圈住一处）"
        p.write_text(s.replace(old_string, new_string, 1), encoding="utf-8", newline="\n")
        return "OK patched"
    if action == "write_file":
        p = _child(d, file)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
        return f"OK {name}/{file}"
    if action == "delete":
        shutil.rmtree(d)
        return f"OK deleted {name}"
    return f"ERROR action={action}（create/patch/write_file/delete）"
