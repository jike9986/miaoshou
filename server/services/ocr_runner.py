from __future__ import annotations
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any
logger = logging.getLogger(__name__)
_WORKER = Path(__file__).with_name("ocr_worker.py")
def run_ocr_batch(paths: list[Path], *, timeout: float = 180.0) -> dict[str, Any]:
    if not paths:
        return {}
    payload = json.dumps([str(p) for p in paths], ensure_ascii=False)
    try:
        proc = subprocess.run(  # noqa: S603 - 固定参数，input 走 stdin
            [sys.executable, str(_WORKER)],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            text=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("OCR 子进程超时（%ss），本批退回待复核", timeout)
        return {}
    except Exception as exc:  # noqa: BLE001 - 子进程起不来也不能让主服务挂
        logger.warning("OCR 子进程启动失败：%s", exc)
        return {}
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", "replace")[-400:]
        logger.warning("OCR 子进程退出码 %s：%s", proc.returncode, stderr)
        return {}
    try:
        data = json.loads((proc.stdout or b"").decode("utf-8", "replace"))
    except json.JSONDecodeError:
        logger.warning("OCR 子进程输出无法解析")
        return {}
    return data if isinstance(data, dict) else {}
