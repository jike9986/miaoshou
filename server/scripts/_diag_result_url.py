"""诊断「译文图上传后不可访问」是否真实（2026-12-07）。"""
import sys
import os
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from core.config import get_settings
from db.session import SessionLocal
from models.image_job import ImageJob
from services import warehouse_service

db = SessionLocal()
try:
    jobs = (db.query(ImageJob)
            .filter(ImageJob.status == "ready", ImageJob.filename.isnot(None))
            .order_by(ImageJob.updated_at.desc()).limit(12).all())
    print(f"=== 抽 {len(jobs)} 个 ready 且有 filename 的任务 ===")
    settings = get_settings()
    results_dir = settings.image_results_dir
    print(f"  image_results_dir = {results_dir}")
    print(f"  目录存在: {os.path.isdir(results_dir)}")

    AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
    AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/") + "/"

    for j in jobs[:8]:
        path = os.path.join(str(results_dir), str(j.filename))
        on_disk = os.path.isfile(path)
        size = os.path.getsize(path) if on_disk else 0
        print(f"\n  job={j.id[:14]} product={j.product_id} source={j.source}")
        print(f"    filename={str(j.filename)[:60]}")
        print(f"    result_url={str(j.result_url)[:70]}")
        print(f"    本地文件存在={on_disk} 大小={size}")
        # 试算出公网地址
        guess = AUTO_BASE + str(j.filename)
        print(f"    猜测公网地址: {guess[:90]}")
        for method in ("HEAD", "GET"):
            cmd = ["curl", "-s", "-o", "/dev/null", "-m", "10", "-w", "%{http_code}"]
            if method == "HEAD":
                cmd.insert(1, "-I")
            cmd.append(guess)
            c = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
            print(f"      {method} → {c}")
        # 直接调服务函数看它给什么
        url = warehouse_service._public_result_url(j)
        print(f"    _public_result_url() = {url[:90] if url else '(空)'}")
finally:
    db.close()