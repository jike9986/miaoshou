"""从 payload 里保留的 1688 原始地址重新下载图片，修复主图 404 的商品（2026-12-01）。

## 现象

成品仓库 917 件有主图的商品里，269 件的 `imgUrls` 全部指向
`/products/store-<md5>.jpg`，而磁盘上没有这个文件（公网 404），
界面上卡片显示空白。

## 这不是清理任务删的（重要）

  · 临时图床清理只扫 `/auto-temp/`，`/products/` 连目录都不碰；
  · 这些商品的地址是 `/products/store-xxx.jpg`；
  · 成品区 `store-` 前缀文件仍有 6221 个，目录没被清空。

真实原因：早期「入库搬图」在源文件已不可下载时，仍把 URL 改成了成品区
路径，留下一条指向空气的记录。2026-12-02 之后（哈希命名、搬图校验完备）
的商品全部正常。

## 为什么从 1688 找回而不是妙手

妙手草稿已经删了（`此产品在采集箱中已被删除`），拉不回来。
但这些商品的 payload 里**仍保留着上游 1688 的原始图片地址**
（`cbu01.alicdn.com/...`），可以按那些地址重新下载、存进图床、回写 payload。

## 做法

1. 找出主图全缺的商品；
2. 从 payload 里抽出所有 `cbu01.alicdn.com` / `alicdn.com` 图片地址；
3. 下载 → 走 `image_store.persist_payload_images` 存进成品区；
4. 回写 `imgUrls` / `images` / `cover`，同步 `draft_verified_revision`。

逐件独立，一件失败不影响其它。默认 dry-run。

## 用法

    python -X utf8 server/scripts/refetch_missing_product_images.py
    python -X utf8 server/scripts/refetch_missing_product_images.py --apply --limit 20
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
from services import image_store  # noqa: E402
from services.warehouse_service import revision_guard  # noqa: E402

# 上游 1688 的图床域名。这些地址不受我们清理影响，只要商品还在就能重新下载。
UPSTREAM_RE = re.compile(
    r'https?://[^"\'\\\s]+(?:cbu01\.alicdn\.com|alicdn\.com)[^"\'\\\s]*?\.(?:jpg|jpeg|png|webp)',
    re.IGNORECASE,
)


def _product_dir() -> Path | None:
    raw = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip()
    path = Path(raw) if raw else Path("/var/www/tk-product-automation/products")
    return path if path.is_dir() else None


def _missing_all(product: Product, product_dir: Path) -> bool:
    payload = product.payload if isinstance(product.payload, dict) else {}
    urls = [u for u in (payload.get("imgUrls") or []) if isinstance(u, str) and u]
    if not urls:
        return False
    return all(not (product_dir / u.split("/")[-1]).is_file() for u in urls)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真的下载并改库")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少件（0=全部）")
    args = parser.parse_args()

    product_dir = _product_dir()
    if product_dir is None:
        print("找不到成品区目录", file=sys.stderr)
        return 2
    print(f"成品区：{product_dir}")

    db = SessionLocal()
    fixed = 0
    no_source = 0
    failed: list[dict] = []
    try:
        targets = [p for p in db.query(Product).order_by(Product.id).all()
                   if _missing_all(p, product_dir)]
        if args.limit:
            targets = targets[: args.limit]
        print(f"主图全缺：{len(targets)} 件"
              + ("" if args.apply else "（dry-run）"))

        for product in targets:
            entry: dict = {"id": product.id, "detailId": product.detail_id}
            try:
                payload = dict(product.payload or {})
                text = json.dumps(payload, ensure_ascii=False)
                upstream = list(dict.fromkeys(UPSTREAM_RE.findall(text)))
                if not upstream:
                    no_source += 1
                    entry["skip"] = "payload 里没有上游原始地址"
                    print(json.dumps(entry, ensure_ascii=False))
                    continue
                entry["upstream"] = len(upstream)
                if not args.apply:
                    print(json.dumps(entry, ensure_ascii=False))
                    continue
                payload["imgUrls"] = upstream
                report = image_store.persist_payload_images(payload)
                revision_guard(db, product, None, action="重新拉取商品图片")
                product.payload = payload
                kept = [u for u in (payload.get("imgUrls") or [])
                        if isinstance(u, str) and u]
                product.images = kept
                product.cover = kept[0] if kept else ""
                if (product.automation_result
                        and product.draft_verified_revision is not None):
                    product.draft_verified_revision = int(product.revision or 0)
                db.commit()
                fixed += 1
                entry["persisted"] = report
                print(json.dumps(entry, ensure_ascii=False)[:300])
            except Exception as exc:  # noqa: BLE001 - 单件失败继续
                db.rollback()
                entry["error"] = f"{type(exc).__name__}: {exc}"
                failed.append(entry)
                print(json.dumps(entry, ensure_ascii=False)[:300])
        print(f"\n修复 {fixed} 件，无上游地址 {no_source} 件，失败 {len(failed)} 件")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
