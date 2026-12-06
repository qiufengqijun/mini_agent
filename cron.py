"""定时任务：每 SCAN_SECONDS 秒扫一遍 conf/jobs.json，到期的跑一轮 agent，答案追加到 out/<名字>.log。
只在 `--cron` 常驻进程里按时跑；chat / 微信里的 cronjob 只建、删、手跑一次，不在这里排队。
"""

import os, tempfile, threading, time
from pathlib import Path

from . import config, registry
from .loop import agent
from .ui import log

SCAN_SECONDS = 10


def run_once(prompt: str) -> str:
    """跑一轮 agent 只取最终答案：会话写临时文件、跑完删——压缩要整段换名，空设备（nul）换不了。
    chat 里 action=run 也走这里：先按「没人守终端」跑，和 --cron 里一模一样，
    任务在定时里做不了的写操作，别借一次手跑就做成了。
    """
    fd, name = tempfile.mkstemp(prefix="_job_", suffix=".jsonl", dir=config.OUT)
    os.close(fd)
    tmp = Path(name)
    was = registry.APPROVER
    registry.APPROVER = False  # 定时任务没人点头：工具表里只发不要审批的

    try:
        return agent(prompt, session_file=tmp)
    finally:
        registry.APPROVER = was
        tmp.unlink(missing_ok=True)


_STAMP = "%Y-%m-%d %H:%M:%S"  # jobs.json 里 last 的写法：手写、翻看都认这一种


def tick() -> None:
    """扫一遍，跑到期的任务。"""
    store = config.jobs()

    for job in store:
        try:
            try:  # 到期判据：距上次跑够 every 秒；last 空着或写坏了当 0（立刻到期）
                last = time.mktime(time.strptime(job.get("last") or "", _STAMP))
            except (TypeError, ValueError):
                last = 0.0
            if time.time() - last < float(job["every"]): continue

            if Path(job["name"]).name != job["name"]: raise ValueError("名字不能带路径分隔符")
            job["last"] = time.strftime(_STAMP)

            # 重读再合并 last：跑的过程中可能加了新任务，整份回写会抹掉它
            config.jobs([{**j, "last": job["last"]} if j.get("name") == job["name"] else j for j in config.jobs()])
            log(f"\n[cron] {job['name']}")
            answer = run_once(job["prompt"])
            log(answer)

            with (config.OUT / f"{job['name']}.log").open("a", encoding="utf-8", newline="\n") as fp:
                fp.write(f"[{time.strftime(_STAMP)}] {answer}\n")
        except Exception as e:  # 一条坏任务别拖住其它：记一行，下一轮再来。SystemExit 不在此列，它会把整轮带走
            log(f"[cron] 跳过坏任务 {job.get('name', job)}：{type(e).__name__}: {e}")


def loop_forever() -> None:
    """`--cron`：没有对话的常驻进程，Ctrl+C 退出。"""
    log(f"cron 模式：每 {SCAN_SECONDS} 秒扫 conf/jobs.json，输出写入 out/<名字>.log（Ctrl+C 退出）")
    names = [j.get("name", "?") for j in config.jobs()]  # 手写坏的任务没有名字：照样列出来，跑的时候再逐个跳过
    log(f"待跑任务：{'、'.join(names) if names else '(空，往 conf/jobs.json 里加一条就行)'}")

    for old in config.OUT.glob("_job_*.jsonl"):  # 上回被硬杀时没来得及删的临时会话；一小时内的可能还有别的进程在用
        if old.stat().st_mtime < time.time() - 3600: old.unlink(missing_ok=True)
    try:
        while True:
            done = threading.Event()  # 模型调用是阻塞读，Windows 上 Ctrl+C 打不断，只能扔进工作线程，主线程守 done

            def work():
                try:
                    tick()
                finally:
                    done.set()  # tick 崩了也要叫醒主循环，否则它一直等
            threading.Thread(target=work, daemon=True).start()

            while not done.wait(0.2):  # 不带超时的 wait 在 Windows 上叫不醒，Ctrl+C 就卡住了
                pass
            time.sleep(SCAN_SECONDS)
    except KeyboardInterrupt:  # Ctrl+C 是正常停机，不是异常
        log("\n退出")
