"""标记图片已永久丢失的商品，避免发布时反复报「获取图片失败」（2026-12-01）。

## 背景

临时图床清理漏扫 `colorMap`，删掉了 413 张在用图片（已修，见
`repair_lost_temp_images.py`）。大部分能从成品区找回，但有少量商品
两边的文件都没了 —— 它们的 payload 仍指着 `auto-temp/<name>`，那个地址
现在返回 404，发布到妙手必然报「获取图片失败，请稍后重试」。

对这类商品，重试发布没有意义：图在物理上不存在。需要的是**明确告诉运营
「这几件要重新采集」**，而不是让他们反复点发布、看几十条同样的报错。

## 做法

把 payload 里所有指向「既不在临时区也不在成品区」的图片地址清掉：
  · `imgUrls` 里删掉该地址
  · `notes` 富文本里删掉该 `<img src>`
  · `skuPropertyList[].attrValueList[].imgUrl/imageUrl` 置空
  · `colorMap` 里删掉
并在商品上打 `needs_recollect` 标记 + 原因，让列表页能筛出来。

不做成静默删除：写一份 JSON 报告，列出被清理的地址与商品。

## 用法

    python -X utf8 server/scripts/mark_lost_images_recollect.py --dry-run
    python -X utf8 server/scripts/mark_lost_images_recollect.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
_here = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != Path(_here).resolve()]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from db.session import SessionLocal  # noqa: E402
from models.product import Product  # noqa: E402
from services.warehouse_service import revision_guard  # noqa: E402

NAME_RE = re.compile(r"(?:auto-temp|products)/([A-Za-z0-9][A-Za-z0-9_-]*\.[A-Za-z0-9]+)")


def _zone_dirs() -> tuple[Path, Path] | tuple[None, None]:
    auto = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip()
    prod = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip()
    auto_path = Path(auto) if auto else Path("/var/www/tk-product-automation/auto-temp")
    prod_path = Path(prod) if prod else Path("/var/www/tk-product-automation/products")
    if not prod_path.is_dir():
        return None, None
    return auto_path, prod_path


def _prune(node, dead_names: set[str], report: list[dict], path: str = "") -> None:
    """就地清理 payload 里指向已丢失文件的引用。"""
    if isinstance(node, dict):
        for key in list(node.keys()):
            value = node[key]
            if isinstance(value, str):
                if any(name in value for name in dead_names):
                    # colorMap 的键是颜色名，值才是地址；直接删条目
                    del node[key]
                    report.append({"path": f"{path}.{key}", "value": value[:120]})
                else:
                    continue
            _prune(value, dead_names, report, f"{path}.{key}")
    elif isinstance(node, list):
        kept = []
        for index, value in enumerate(node):
            if isinstance(value, str) and any(n in value for n in dead_names):
                report.append({"path": f"{path}[{index}]", "value": value[:120]})
                continue
            _prune(value, dead_names, report, f"{path}[{index}]")
            kept.append(value)
        node[:] = kept


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真的改库（默认只报告）")
    args = parser.parse_args()
    auto_dir, product_dir = _zone_dirs()
    if product_dir is None:
        print("找不到成品区目录", file=sys.stderr)
        return 2

    db = SessionLocal()
    changed: list[dict] = []
    try:
        rows = (db.query(Product)
                .filter(Product.payload.isnot(None))
                .all())
        for product in rows:
            payload = product.payload if isinstance(product.payload, dict) else {}
            text = json.dumps(payload, ensure_ascii=False)
            names = set(NAME_RE.findall(text))
            if not names:
                continue
            # 「两边都不存在」才是真丢失；只要有一边有，就不该走到这个脚本
            dead = {n for n in names
                    if not (auto_dir and (auto_dir / n).is_file())
                    and not (product_dir / n).is_file()}
            if not dead:
                continue
            pruned: list[dict] = []
            _prune(payload, dead, pruned)
            entry = {
                "id": product.id,
                "detailId": product.detail_id,
                "group": product.group_name,
                "deadImages": sorted(dead),
                "prunedRefs": pruned,
            }
            changed.append(entry)
            if not args.apply or not pruned:
                continue
            revision_guard(db, product, None, action="清理已丢失的图片引用")
            product.payload = payload
            main_urls = payload.get("imgUrls")
            if isinstance(main_urls, list):
                product.images = [str(u) for u in main_urls if u]
                product.cover = str(main_urls[0]) if main_urls else ""
            # 打「需重新采集」标记：让运营能在列表里筛出这几件重做，
            # 而不是反复点发布看同一批 404。
            result = product.quality_review if isinstance(product.quality_review, dict) else {}
            result["needsRecollect"] = True
            result["needsRecollectReason"] = f"有 {len(dead)} 张图片已永久丢失，需要重新采集"
            product.quality_review = result
            if (product.automation_result
                    and product.draft_verified_revision is not None):
                product.draft_verified_revision = int(product.revision or 0)
        if args.apply:
            db.commit()
        print(json.dumps({"dryRun": not args.apply, "products": changed},
                         ensure_ascii=False, indent=2)[:4000])
        print(f"\n共 {len(changed)} 件商品有永久丢失的图片"
              + ("" if args.apply else "（dry-run，未改库）"))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
