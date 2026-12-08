"""Process-local runtime state shared across chat, runs, and session routers."""

import time

locks: set[tuple[str, str]] = set()

# 后台运行登记：前端断开（刷新/关页）不再中止任务，事件先攒在内存里供重连读取
LIVE_RUNS: dict[tuple[str, str], dict] = {}
RUN_EVENTS: dict[str, list[dict]] = {}
RUN_ENDED: dict[str, float] = {}
BG_TASKS: set = set()


def prune_runs(keep_seconds: int = 900) -> None:
    now_ts = time.time()
    for rid, ended in list(RUN_ENDED.items()):
        if now_ts - ended > keep_seconds:
            RUN_ENDED.pop(rid, None)
            RUN_EVENTS.pop(rid, None)
