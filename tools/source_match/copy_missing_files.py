"""把 payload 引用但图床上不存在的译文图，按原文件名补传到 products/。

## 背景

`image_upload.upload_image()` 上传时可能改过文件名（去掉 job id 前缀），
而 payload 里存的是完整文件名。结果 URL 指向一个不存在的文件 → 404 → 妙手裂图。

本脚本：找 payload 里 404 的图片，用 image_results_dir 下的同名文件
补传，并保持 payload 里的文件名不变（直接复制到对应路径）。
"""
import argparse
import os
import re
import shutil
import warnings

warnings.filterwarnings("ignore")

from core.config import get_settings  # noqa: E402
from db.session import SessionLocal  # noqa: E402
from models import ImageJob, Product  # noqa: E402

WEB_ROOT = "/var/www/tk-product-automation"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    results_dir = str(get_settings().image_results_dir)
    db = SessionLocal()
    try:
        products = (db.query(Product)
                    .filter(Product.deleted_at.is_(None),
                            Product.automation_result.is_(True)).all())
        total_missing = total_fix = 0
        for p in products:
            payload = p.payload or {}
            notes = str(payload.get("notes") or "")
            urls = list(payload.get("imgUrls") or [])
            urls += re.findall(r"https?://[^\s\"'<>]+", notes)

            missing = []
            for u in set(str(x) for x in urls):
                rel = u.split("/tk-product-automation/", 1)[-1]
                if not os.path.isfile(os.path.join(WEB_ROOT, rel)):
                    missing.append(rel)
            if not missing:
                continue

            total_missing += len(missing)
            print(f"  {p.detail_id} 缺 {len(missing)} 张：")
            for rel in missing:
                name = rel.rsplit("/", 1)[-1]
                # 在 image-results 里找：完整名 或 以 _name 结尾
                cands = [
                    os.path.join(results_dir, name),
                ]
                jobs = (db.query(ImageJob)
                        .filter(ImageJob.product_id == p.id,
                                ImageJob.filename.isnot(None)).all())
                for job in jobs:
                    if job.filename and job.filename.endswith(name):
                        cands.append(os.path.join(results_dir, job.filename))
                src = next((c for c in cands if os.path.isfile(c)), None)
                if src is None:
                    print(f"      {name[:24]} 本地无源文件")
                    continue
                print("      %s <- %s" % (name[:24], os.path.basename(src)[:24]))
                if args.apply:
                    dst = os.path.join(WEB_ROOT, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copyfile(src, dst)
                    try:
                        shutil.chown(dst, "miaoshou-listing-v2", "miaoshou-listing-v2")
                    except (LookupError, PermissionError):
                        pass
                    os.chmod(dst, 0o644)
                total_fix += 1

        print(f"\n缺失 {total_missing} 张，可补 {total_fix} 张（apply={args.apply}）")
    finally:
        db.close()


if __name__ == "__main__":
    main()