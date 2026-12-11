"""Send install progress to the console or to the Windows desktop controller."""

import json
import os
import sys


LABELS = {
    "download": "下载",
    "cache-hit": "复用已校验缓存",
    "build-from-pinned-source": "构建固定版本",
    "install-locked-packages": "安装锁定依赖",
}
DETAILS = {
    "preflight and pinned component plan": "检查环境和固定版本计划",
    "independent Python environments": "准备独立 Python 环境",
    "verified upstream sources and compatibility patches": "校验外部源码及既有兼容补丁",
    "optional external assets": "准备已选外部组件",
    "independent instance initialization": "初始化独立实例",
}
STAGES = {f"{number}/5": number for number in range(1, 6)}


def progress(step, item):
    if os.getenv("FFA_TRANSFER_PROGRESS") == "1" and step in STAGES:
        event = {"version": 1, "stage": STAGES[step], "total": len(STAGES)}
        message = "install-stage: " + json.dumps(event)
    else:
        message = f"{LABELS.get(step, step)}: {DETAILS.get(item, item)}"
    print(f"[Fat-Fish-Assistant] {message}", file=sys.stderr, flush=True)
