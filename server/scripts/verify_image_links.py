"""体检：成品仓库里有多少图片地址是死链，并按原因分类（2026-12-01）。

## 为什么需要这个脚本

一天之内出现过两次「图片看不到」，两次的原因不同：

  1. 临时图床清理漏扫 `colorMap`，把在用的临时图删了（已修：递归扫描 + 默认不删）
  2. 修复脚本 v1 用**全局字符串替换**把 `/auto-temp/` 全改成 `/products/`，
     即使该文件在成品区并不存在 —— 于是 URL 指向空气；
     更糟的是这些临时区文件随即变成"没人引用"，被下一轮清理删掉

两次都不是「图片自己丢的」，而是**代码主动把引用改坏了**。
所以需要一个能随时跑、只看事实的体检脚本，而不是靠猜。

## 输出

按原因分组，并给出可恢复性判断：

  · `products-missing`  指向 `/products/` 但文件不存在
  · `autotemp-missing`  指向 `/auto-temp/` 但文件不存在
  · `upstream-only`     只剩上游(1688/妙手)地址，属于正常（还没固化）
  · `ok`                至少一张主图能落到磁盘

## 用法

    python -X utf8 server/scripts/verify_image_links.py
    python -X utf8 server/scripts/verify_image_links.py --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
_here = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != Path(_here).resolve()]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from db.session import SessionLocal  # noqa: E402
from models.product import Product  # noqa: E402


def _dirs() -> dict[str, Path]:
    auto_raw = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip()
    prod_raw = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip()
    root = Path("/var/www/tk-product-automation")
    found = {
        "auto-temp": Path(auto_raw) if auto_raw else root / "auto-temp",
        "products": Path(prod_raw) if prod_raw else root / "products",
        "results": Path("/var/lib/miaoshou-listing-v2/image-results"),
    }
    return {name: path for name, path in found.items() if path.is_dir()}


def _exists(name: str, dirs: dict[str, Path]) -> bool:
    return any((path / name).is_file() for path in dirs.values())


def _zone_of(url: str) -> str:
    if "/products/" in url:
        return "products"
    if "/auto-temp/" in url:
        return "auto-temp"
    return "upstream"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", help="把明细写到这个文件")
    args = parser.parse_args()

    dirs = _dirs()
    print("扫描目录：" + ", ".join(f"{k}={v}" for k, v in dirs.items()))

    db = SessionLocal()
    try:
        rows = db.query(Product).order_by(Product.id).all()
        counter: Counter[str] = Counter()
        by_account: Counter[str] = Counter()
        detail: list[dict] = []
        for product in rows:
            payload = product.payload if isinstance(product.payload, dict) else {}
            urls = [u for u in (payload.get("imgUrls") or [])
                    if isinstance(u, str) and u]
            if not urls:
                counter["no-image"] += 1
                continue
            zones = {_zone_of(u) for u in urls}
            alive = [u for u in urls if _exists(u.split("/")[-1], dirs)]
            if alive:
                counter["ok"] += 1
                continue
            if "products" in zones:
                reason = "products-missing"
            elif "auto-temp" in zones:
                reason = "autotemp-missing"
            else:
                reason = "upstream-only"
            counter[reason] += 1
            by_account[str(product.account_id)] += 1
            detail.append({
                "id": product.id,
                "detailId": product.detail_id,
                "accountId": product.account_id,
                "group": product.group_name,
                "reason": reason,
                "imageCount": len(urls),
            })
        print("\n=== 主图状态 ===")
        labels = {
            "ok": "正常",
            "products-missing": "指向成品区但文件不存在",
            "autotemp-missing": "指向临时区但文件不存在",
            "upstream-only": "只有上游地址（未固化，正常）",
            "no-image": "没有主图",
        }
        for key in ("ok", "products-missing", "autotemp-missing",
                    "upstream-only", "no-image"):
            if counter[key]:
                print(f"  {labels[key]:<28s} {counter[key]:5d} 件")
        if by_account:
            print("\n=== 死链按账号 ===")
            for account_id, count in by_account.most_common():
                print(f"  账号 {account_id}: {count} 件")
        if args.json:
            Path(args.json).write_text(
                json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n明细已写入 {args.json}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
