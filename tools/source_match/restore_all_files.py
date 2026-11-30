"""按妙手副稿里失败的 URL 文件名，从本地 results 补齐图床文件（全量）。

## 根因（2026-11-28 查清）

`image_upload.upload_image()` 生成的 URL 文件名是
`<job id 前10位> + <本地文件名>`，但本地 results 里的实际文件名
只有 `<本地文件名>` 的 64 位哈希部分（没有 job id 前缀）。
某些路径下文件复制失败，于是：
  · URL 能生成（猜出来的名字）
  · 磁盘上没这个文件
  · 妙手 → 404 → 编辑页裂图

本脚本处理**所有**商品（含妙手已删的），从本地库 payload 里取 URL，
按「去掉前 10 位前缀后匹配本地文件」的规则补齐。
"""
import argparse
import os
import re
import shutil
import warnings

warnings.filterwarnings("ignore")

from core.config import get_settings  # noqa: E402
from db.session import SessionLocal  # noqa: E402
from models import Product  # noqa: E402

WEB = "/var/www/tk-product-automation"


def candidate_names(name: str) -> list[str]:
    """给一个 URL 文件名，列出可能的本地文件名。"""
    out = [name]
    # 去掉开头的 10 位 job id 前缀：0b9f47aef4f4e1486... -> f4e1486...
    if len(name) > 10:
        out.append(name[10:])
    # 有的拼了 10 位 + 原名的前半段，尝试所有可后缀
    for cut in range(0, min(len(name) - 8, 24)):
        out.append(name[cut:])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    results = str(get_settings().image_results_dir)
    db = SessionLocal()
    try:
        products = (db.query(Product)
                    .filter(Product.deleted_at.is_(None),
                            Product.automation_result.is_(True)).all())

        fixed = lost = 0
        for p in products:
            payload = p.payload or {}
            notes = str(payload.get("notes") or "")
            urls = [str(x) for x in (payload.get("imgUrls") or [])]
            urls += re.findall(r"https?://[^\s\"'<>]+", notes)

            for u in dict.fromkeys(urls):
                rel = u.split("/tk-product-automation/", 1)[-1]
                dst = os.path.join(WEB, rel)
                if os.path.isfile(dst) and os.path.getsize(dst) > 3000:
                    continue
                name = rel.rsplit("/", 1)[-1]
                src = None
                for cand in candidate_names(name):
                    path = os.path.join(results, cand)
                    if os.path.isfile(path) and os.path.getsize(path) > 3000:
                        src = path
                        break
                if src is None:
                    lost += 1
                    continue
                if args.apply:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copyfile(src, dst)
                    try:
                        shutil.chown(dst, "miaoshou-listing-v2",
                                     "miaoshou-listing-v2")
                    except (LookupError, PermissionError):
                        pass
                    os.chmod(dst, 0o644)
                fixed += 1

        print(f"可补 {fixed} 个文件，本地找不到源 {lost} 个（apply={args.apply}）")
    finally:
        db.close()


if __name__ == "__main__":
    main()