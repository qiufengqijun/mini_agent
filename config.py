"""路径、配置取值、conf/ 下 json 的读写。"""

import json, os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent  # 包目录就是工作根，全部相对路径从它算
CONF, OUT, SKILLS = ROOT / "conf", ROOT / "out", ROOT / "skills"
SESSIONS = Path(os.environ.get("MINI_SESSIONS") or ROOT / "sessions")  # 子代理把它指到临时目录，会话就不混进用户的 /sessions


def ensure_dirs() -> None:
    """首次运行时把四个目录建出来。"""

    for d in (CONF, OUT, SKILLS, SESSIONS): d.mkdir(parents=True, exist_ok=True)


def load() -> dict[str, dict]:
    """每次现读不缓存，改完立刻生效。config.yaml 里有密钥，永不打印。"""
    return yaml.safe_load((CONF / "config.yaml").read_text(encoding="utf-8"))


def get(key: str):
    """按「段.键」取一项；写错就是 KeyError，错的是调用方。"""
    sec, _, name = key.partition(".")
    return load()[sec][name]


def save(path, text: str) -> None:
    """先写 .tmp 再改名：半路崩了不留半个文件，两个进程同时写也不抢。"""
    p = Path(path)
    tmp = p.with_name(f".{os.getpid()}.{p.name}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, p)


def dump(path, obj) -> None:
    """json 统一写法：缩进 2、中文原样、末尾换行。"""
    save(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def jobs(rows: list | None = None) -> list:
    """conf/jobs.json：定时进程和 cronjob 工具共用这一份；给了 rows 就整份覆盖。"""
    path = CONF / "jobs.json"

    if rows is not None:
        dump(path, rows)
        return rows
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
