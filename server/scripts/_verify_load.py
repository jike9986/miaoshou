"""验收：OCR 线程数与商品并发上限是否已按核数生效。"""
import os
import subprocess

print("=== 核数 ===")
cores = os.cpu_count() or 0
print(f"  CPU 核数 = {cores}")

print("\n=== 商品并发上限（应为 核数-1 = 3）===")
try:
    from api import collect_box

    limit = getattr(collect_box, "_process_slots_limit", None)
    print(f"  _process_slots_limit() = {limit() if limit else '未定义'}")
    sem = collect_box._PROCESS_SLOTS
    print(f"  _PROCESS_SLOTS 已创建 type={type(sem).__name__}")
except Exception as exc:  # noqa: BLE001
    print(f"  读取失败: {exc}")

print("\n=== OCR 线程数（应为 1）===")
try:
    from services import image_review_service as irs

    print(f"  _ocr_thread_limit() = {irs._ocr_thread_limit()}")

    # 真正加载引擎，量线程数
    import threading

    before = threading.active_count()
    irs._rapidocr_engine()
    print(f"  引擎已加载")
except Exception as exc:  # noqa: BLE001
    print(f"  读取失败: {exc}")

print("\n=== OCR 子进程线程数实测 ===")
try:
    out = subprocess.run(
        ["bash", "-c", "for p in $(pgrep -f ocr_worker | head -3); do "
                       "echo \"pid=$p threads=$(ls /proc/$p/task 2>/dev/null | wc -l)\"; done"],
        capture_output=True, text=True, timeout=15)
    print("  " + (out.stdout.strip() or "(当前无 OCR 子进程)"))
except Exception as exc:  # noqa: BLE001
    print(f"  查询失败: {exc}")

print("\n=== 系统负载 ===")
with open("/proc/loadavg") as fh:
    print(f"  loadavg = {fh.read().strip()}")
