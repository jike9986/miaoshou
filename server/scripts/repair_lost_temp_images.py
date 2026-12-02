"""修复被误删的临时区图片引用（2026-12-01）。

## 事故

临时图床清理任务（`image_upload.referenced_temp_names`）原来只扫 4 个
payload 字段，**漏了 `colorMap`**。于是 `colorMap.<颜色>.imgUrls` /
`.imgUrl` 里在用的图既没被「引用保护」拦下，又过了 14 天保留期 ——

    2026-12-01 19:09:54 临时图床清理：删除 413 张（80.1 MB）

删完妙手发布大面积报「获取图片失败」，几百件商品主图 404。

## 为什么大多能救

入库搬图是**复制到成品区**（`promote_to_product_zone`），原文件留在临时区。
清理删的是临时区那份，成品区那份还在，只是商品 payload 仍指着
`/auto-temp/xxx.jpg`。把地址改指 `/products/xxx.jpg` 就能立即恢复。

实测：154 件商品、1098 处引用，其中 925 处在成品区有同名文件可直接救回，
173 处两边都没有（需要重新采集）。

## 用法

    python -X utf8 server/scripts/repair_lost_temp_images.py --dry-run
    python -X utf8 server/scripts/repair_lost_temp_images.py --apply

默认 dry-run，只报告不改库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
# 脚本自己所在目录必须从 sys.path 里摘掉：那里可能有和包同名的模块，
# 且 `sys.path[0]` 指向 scripts/ 时 `import db.session` 会解析失败
# （"db is not a package"）。把 server 根目录放最前，保证按包导入。
_here = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != Path(_here).resolve()]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from sqlalchemy.orm import Session  # noqa: E402

from db.session import SessionLocal  # noqa: E402
from models.product import Product  # noqa: E402
from services.warehouse_service import revision_guard  # noqa: E402

AUTO_SEGMENT = "/auto-temp/"
PRODUCT_SEGMENT = "/products/"
# 临时区的文件名有两种：`store-<md5>.jpg`（旧的上传命名）和
# `<sha256>.jpg/png`（现在的哈希命名）。只匹配 store-* 会漏掉后者 ——
# 实测 pid=827 的 3 张图在成品区明明存在，却因为不匹配而没被修。
NAME_RE = re.compile(r"auto-temp/([A-Za-z0-9][A-Za-z0-9_-]*\.[A-Za-z0-9]+)")


def _product_zone_dir() -> Path | None:
    """成品区在磁盘上的目录。优先用环境变量，其次用约定路径。"""
    for key in ("AOHUANG_IMAGE_PRODUCT_DIR", "AOHUANG_IMAGE_LOCAL_DIR"):
        raw = os.environ.get(key, "").strip()
        if raw and Path(raw).is_dir():
            return Path(raw)
    fallback = Path("/var/www/tk-product-automation/products")
    return fallback if fallback.is_dir() else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真的改库（默认只报告）")
    args = parser.parse_args()
    apply = args.apply

    product_dir = _product_zone_dir()
    if product_dir is None:
        print("找不到成品区目录，无法判断哪些图能救回", file=sys.stderr)
        return 2
    print(f"成品区目录：{product_dir}")

    db: Session = SessionLocal()
    try:
        rows = (db.query(Product)
                .filter(Product.payload.isnot(None))
                .all())
        stats = {"products": 0, "refs": 0, "recoverable": 0,
                 "missing": 0, "rewritten": 0}
        missing_names: list[str] = []
        for product in rows:
            payload = product.payload if isinstance(product.payload, dict) else {}
            text = json.dumps(payload, ensure_ascii=False)
            names = set(NAME_RE.findall(text))
            if not names:
                continue
            stats["products"] += 1
            stats["refs"] += len(names)
            recoverable: set[str] = set()
            for name in names:
                if (product_dir / name).is_file():
                    recoverable.add(name)
                    stats["recoverable"] += 1
                else:
                    stats["missing"] += 1
                    missing_names.append(name)
            if not recoverable:
                continue
            stats["rewritten"] += 1
            if not apply:
                continue
            revision_guard(db, product, None, action="修复图片地址")
            # **逐个文件替换**：只把「成品区确实有同名文件」的地址改过去。
            # 整段 replace 会把缺失文件也指向不存在的 products/ 地址，
            # 那样连原来的临时区地址都没了，反而更难排查。
            new_text = text
            for name in recoverable:
                new_text = new_text.replace(f"{AUTO_SEGMENT}{name}",
                                            f"{PRODUCT_SEGMENT}{name}")
            product.payload = json.loads(new_text)
            main_urls = product.payload.get("imgUrls")
            if isinstance(main_urls, list) and main_urls:
                product.images = [str(u) for u in main_urls if u]
                product.cover = str(main_urls[0])
            # 改字段必须同步核验版本，否则商品会从自动化结果页消失
            if (product.automation_result
                    and product.draft_verified_revision is not None):
                product.draft_verified_revision = int(product.revision or 0)
        if apply:
            db.commit()
        print(f"含临时区引用的商品：{stats['products']} 件")
        print(f"引用去重后：{stats['refs']} 处")
        print(f"  成品区有同名、可救回：{stats['recoverable']} 处")
        print(f"  两边都没有、需重新采集：{stats['missing']} 处")
        print(f"已改写商品：{stats['rewritten']} 件" if apply
              else f"可改写商品：{stats['rewritten']} 件（dry-run，未改库）")
        if missing_names:
            preview = ", ".join(sorted(set(missing_names))[:5])
            print(f"缺失样例：{preview}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
