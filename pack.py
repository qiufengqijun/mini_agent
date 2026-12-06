"""整个项目 ↔ 一个 md：把文件都收进 mini_agent.md，也能按 md 原样还原成项目。

用法：
  python pack.py pack [--out 文件名]           # 默认收成 mini_agent.md
  python pack.py unpack [md] [--dir 目录]      # 默认还原到 mini_agent_restored/

md 的样子：每个文件一个 `## 路径` 标题，下面一个代码块装着全文。
收哪些：git 列出来的文件（已跟踪 + 未跟踪但没被 .gitignore 忽略），忽略的一律不收。
二进制存 base64（```base64）；文件末尾没换行在围栏后缀 noeol；围栏长度按正文最长反引号串自动加长。
注意：conf/config.yaml 里的 api_key 会原样进 md，md 别外传。
"""

import argparse
import base64
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FENCE = re.compile(r"^(`{3,})[ \t]*([\w -]*)$")
LANG = {"py": "python", "md": "markdown", "yaml": "yaml", "yml": "yaml", "json": "json", "toml": "toml",
        "sh": "bash", "ps1": "powershell", "bat": "bat", "cmd": "bat", "csv": "csv", "html": "html",
        "js": "javascript", "ts": "typescript", "css": "css", "sql": "sql", "xml": "xml"}


def _ignore_rules() -> list[re.Pattern]:
    """没有 git 时（还原出来的副本）按 .gitignore 自己算忽略，够覆盖常见的写法。"""
    gi = ROOT / ".gitignore"
    rules = []
    for line in gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []:
        pat = line.strip()
        if not pat or pat.startswith(("#", "!")):
            continue
        dir_only = pat.endswith("/")
        pat = pat.strip("/")
        glob = "".join(".*" if p == "**" else "[^/]*" if p == "*" else "[^/]" if p == "?" else re.escape(p)
                       for p in re.findall(r"\*\*|\*|\?|[^*/?]+", pat))
        tail = r"(/.*)?$" if dir_only else r"$"
        body = f"^{glob}{tail}" if "/" in pat or dir_only else rf"(^|/){glob}(/|$)"
        rules.append(re.compile(body))
    return rules


def _files() -> list[str]:
    """git 视角下的全部文件：已跟踪 + 没被忽略的新文件；不在仓库里就退回 .gitignore 自己算。"""
    git = ["git", "-C", str(ROOT).replace("\\", "/"), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    try:
        out = subprocess.run(git, capture_output=True, check=True).stdout.decode("utf-8")
    except (FileNotFoundError, subprocess.CalledProcessError):
        rules = _ignore_rules()
        return sorted(p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*")
                      if p.is_file() and ".git/" not in p.relative_to(ROOT).as_posix()
                      and not any(r.search(p.relative_to(ROOT).as_posix()) for r in rules))
    return sorted(x for x in out.split("\0") if x)


def _fence(text: str) -> str:
    """围栏要比正文里最长的反引号串更长，否则正文里的 ``` 会提前闭合。"""
    return "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)


def pack(out: Path) -> None:
    out = out.resolve()
    parts, count = ["# mini_agent\n\n整个项目的单文件快照，`python pack.py unpack` 可还原成完整项目。\n"], 0

    for name in _files():
        src = ROOT / name
        if src.resolve() == out:
            continue
        raw = src.read_bytes()
        try:
            text, info = raw.decode("utf-8"), LANG.get(Path(name).suffix.lstrip(".").lower(), "text")
            if "\0" in text:  # 有 NUL 就不是给人看的文本，按二进制存
                raise UnicodeDecodeError("utf-8", raw, 0, 1, "NUL")
        except UnicodeDecodeError:
            text, info = base64.encodebytes(raw).decode("ascii"), "base64"
        if text.endswith("\n"):
            text = text[:-1]  # 末尾这个换行当分隔符，正文里不再重复
        elif info != "base64":
            info += " noeol"
        fence = _fence(text)
        parts.append(f"## {name}\n\n{fence}{info}\n{text}\n{fence}\n")
        count += 1

    out.write_text("\n".join(parts), encoding="utf-8", newline="\n")
    print(f"收了 {count} 个文件 → {out}（{out.stat().st_size:,} 字节）")


def _target(md: Path, dirname: str | None) -> Path:
    dest = Path(dirname).resolve() if dirname else md.parent / f"{md.stem}_restored"
    if dest.exists() and any(dest.iterdir()):
        sys.exit(f"目标目录不空：{dest}（换 --dir 或先清空）")
    return dest


def _safe(dest: Path, name: str) -> Path:
    """md 是外部数据：只接相对路径，不许跳出目标目录。"""
    p = Path(name)
    if p.is_absolute() or ".." in p.parts:
        sys.exit(f"路径不合法，拒绝还原：{name}")
    full = (dest / p).resolve()
    if dest.resolve() not in full.parents:
        sys.exit(f"路径跳出目标目录，拒绝还原：{name}")
    return full


def unpack(md: Path, dirname: str | None) -> None:
    # newline="" 关掉换行转换，否则 CRLF 文件还原回来会变成 LF，字节就对不上了
    with md.open("r", encoding="utf-8", newline="") as f:
        lines = f.read().split("\n")
    dest, count, i = _target(md, dirname), 0, 0
    while i < len(lines):
        line = lines[i]
        if not line.startswith("## "):
            i += 1  # 代码块里的 ## 也长这样，靠下面跳过整块来区分
            continue
        name = line[3:].strip()
        start = next((j for j in range(i + 1, len(lines)) if lines[j].strip()), None)
        m = FENCE.match(lines[start]) if start is not None else None
        if not m:
            sys.exit(f"「## {name}」下面没有代码块，md 被改坏了")
        end = next((k for k in range(start + 1, len(lines)) if lines[k] == m.group(1)), None)
        if end is None:
            sys.exit(f"{name} 的代码块没闭合，md 被截断了")

        info = m.group(2).split()
        body = "\n".join(lines[start + 1:end])
        raw = base64.b64decode(body) if "base64" in info else (body + ("" if "noeol" in info else "\n")).encode("utf-8")
        dst = _safe(dest, name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        count += 1
        i = end + 1

    print(f"还原了 {count} 个文件 → {dest}")


def main() -> None:
    ap = argparse.ArgumentParser(description="项目 ↔ 单文件 md")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack", help="收成一个 md")
    p.add_argument("--out", default=str(ROOT / "mini_agent.md"))
    u = sub.add_parser("unpack", help="按 md 还原项目")
    u.add_argument("md", nargs="?", default=str(ROOT / "mini_agent.md"))
    u.add_argument("--dir", default=None)
    a = ap.parse_args()

    if a.cmd == "pack":
        pack(Path(a.out))
    else:
        unpack(Path(a.md).resolve(), a.dir)


if __name__ == "__main__":
    main()