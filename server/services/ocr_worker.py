"""OCR 子进程工作器：读 stdin 的图片路径列表，识别后把 JSON 打到 stdout，然后退出。

由 `ocr_runner.run_ocr_batch()` 拉起，一批一进程。

**这个进程必须短命。** 它存在的唯一理由就是：onnxruntime 的原生内存在
进程退出时由内核回收 —— 留在主进程里怎么 GC 都收不回来（见 ocr_runner
的模块注释，三次 OOM 的 anon-rss 恒为 6.5 GB）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# ## 为什么必须把 server 根目录塞进 sys.path（2026-12-01 根治）
#
# 负责人：「一直报错为什么一大堆问题能不能从根源解决」。
#
# 这个文件是被 `subprocess.run([sys.executable, ocr_worker.py])` **当脚本**
# 拉起的。Python 当脚本执行时把 `sys.path[0]` 设成**脚本所在目录**
# （server/services），于是 `import services.xxx` 找不到 —— 线上日志一直是：
#
#     OCR 子进程退出码 3：OCR 引擎加载失败：No module named 'services'
#     图片 OCR 全部不可用（True），本次按全部图提交翻译
#
# 后果不只是「OCR 不可用」：**本该被 OCR 筛掉的纯图（没有文字的图）全部被
# 提交翻译**。单件从「只翻有字的几张」变成「21~26 张全翻」，每张 35~50 秒，
# 一件就要十几分钟，前端 300 秒必然超时 → 被判失败 → 入库又说「未处理完成」。
# 一条 bug 引发了后面一整串「不知道为什么突然全是错」。
#
# 脚本自己把上级目录补进 sys.path，比在任何调用方配 PYTHONPATH 都可靠：
# 换 cwd、换启动方式（systemd / 手工 / 测试）都不会再退化成 3 号退出码。
_SERVER_ROOT = Path(__file__).resolve().parent.parent
if str(_SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(_SERVER_ROOT))


def main() -> int:
    raw = sys.stdin.buffer.read()
    try:
        paths = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return 2
    if not isinstance(paths, list):
        return 2

    out: dict[str, str | dict] = {}
    try:
        from services.image_review_service import _rapidocr_engine

        engine = _rapidocr_engine()
    except Exception as exc:  # noqa: BLE001 - 引擎起不来就整体报错
        print(f"OCR 引擎加载失败：{exc}", file=sys.stderr)
        return 3

    for item in paths:
        path = str(item)
        try:
            result = engine(path)
            lines = [str(t) for t in (getattr(result, "txts", None) or [])
                     if str(t).strip()]
            out[path] = {"text": "\n".join(lines), "lines": lines}
            del result
        except Exception as exc:  # noqa: BLE001 - 单张失败记空文本
            out[path] = {"text": "", "lines": [], "error": type(exc).__name__}

    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
