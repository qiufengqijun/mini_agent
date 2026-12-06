"""工作目录与参数：路径常量、config.yaml 取值、conf/ 下 json 的读写、原子写。"""

import json, os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent  # 包目录就是工作根，全部相对路径从它算
CONF, OUT, SKILLS = ROOT / "conf", ROOT / "out", ROOT / "skills"
SESSIONS = Path(os.environ.get("MINI_SESSIONS") or ROOT / "sessions")  # 子代理把它指到临时目录，会话就不混进用户的 /sessions


def ensure_dirs() -> None:
    """首次运行时把四个目录建出来。"""
    for d in (CONF, OUT, SKILLS, SESSIONS):
        d.mkdir(parents=True, exist_ok=True)


def load() -> dict[str, dict]:
    """读取默认配置，按段合并可选的本地配置。"""
    settings = yaml.safe_load((CONF / "config.yaml").read_text(encoding="utf-8"))
    local = CONF / "config.local.yaml"
    try:
        overrides = yaml.safe_load(local.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return settings
    if overrides is None:
        return settings
    if not isinstance(overrides, dict) or any(not isinstance(values, dict) for values in overrides.values()):
        raise ValueError("config.local.yaml 必须按段配置，每段包含键值对")
    for section, values in overrides.items():
        settings.setdefault(section, {}).update(values)
    return settings


def get(key: str):
    """按「段.键」取一项；写错就是 KeyError，错的是调用方。"""
    sec, _, name = key.partition(".")
    return load()[sec][name]


def save(path, text: str) -> None:
    """先写独占名的 .tmp 再换名：崩在中间不会留下半份（JSON 半份等于整份作废），两个进程同时写也不抢同一个临时文件。"""
    p = Path(path)
    tmp = p.with_name(f".{os.getpid()}.{p.name}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, p)


def dump(path, obj) -> None:
    """json 落盘统一格式：缩进 2、中文不转义、末尾换行。"""
    save(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def jobs(rows: list | None = None) -> list:
    """conf/jobs.json：定时进程和 cronjob 工具共用这一份；给了 rows 就整份覆盖。"""
    path = CONF / "jobs.json"
    if rows is not None:
        dump(path, rows)
        return rows
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
