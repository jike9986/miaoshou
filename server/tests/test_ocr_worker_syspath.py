"""OCR 子进程必须能 import services（2026-12-01 根治）。

线上日志长期是：

    OCR 子进程退出码 3：OCR 引擎加载失败：No module named 'services'
    图片 OCR 全部不可用（True），本次按全部图提交翻译

`ocr_worker.py` 是被 `subprocess.run([sys.executable, ocr_worker.py])` 当
**脚本**拉起的，Python 会把 `sys.path[0]` 设成脚本所在目录
（server/services），于是 `import services.xxx` 必然失败。

后果不只是「OCR 不可用」：**本该被 OCR 筛掉的纯图全部被提交翻译**，
单件从「只翻有字的几张」变成 21~26 张全翻，一件要十几分钟，
前端必然超时 → 被判失败 → 入库又说「未处理完成」。

所以这条测试守的是「一根导火索」：脚本自己必须把 server 根目录补进 sys.path。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
WORKER = SERVER_ROOT / "services" / "ocr_worker.py"


def test_worker_can_import_services_package():
    """★ 用「脚本方式」启动，确认 services 可导入（不是 ModuleNotFoundError）。"""
    proc = subprocess.run(
        [sys.executable, str(WORKER)],
        input=json.dumps([]).encode("utf-8"),
        capture_output=True,
        timeout=180,
    )
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    assert "No module named 'services'" not in stderr, (
        f"OCR 子进程仍导入不到 services：{stderr[-300:]}")


def test_worker_patches_syspath_itself():
    """不依赖任何调用方配 PYTHONPATH —— 脚本必须自己补。"""
    text = WORKER.read_text(encoding="utf-8")
    assert "sys.path.insert(0" in text
    assert "Path(__file__).resolve().parent.parent" in text
