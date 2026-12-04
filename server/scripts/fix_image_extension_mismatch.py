"""修复图片 URL 扩展名与实际文件不一致（2026-12-02）。

## 现象

在库 631 件商品里，有 212 处图片地址写的是 `.png`，而磁盘上同名文件是
`.jpg`。URL 因此 404：

    payload: .../products/1165b5dc....png
    磁盘：  .../products/1165b5dc....jpg   ← 文件在，但名字对不上

随机抽 50 件在库商品实测首图，49 个 200、1 个 404，就是这个原因。

## 根因

`image_upload.optimize_product_image()` 会把 PNG 转成 JPEG 以省带宽
（负责人 2026-11-18 要求：PNG 单张最大 3.8 MB，同尺寸 JPG 只有 1/20）。
搬图时文件名跟着换成 `.jpg`：`final_name = f"{stem}{new_ext}"`。

但**引用的改写不是原子的**：payload 里有些位置（详情 notes、colorMap、
SKU 图）在转换之前就写下了 `.png` 地址，转换后没有回头改。
于是「文件在、地址错」，平台取图 404。

## 做法

对每个指向 `/products/` 或 `/auto-temp/` 的地址：

1. 精确同名文件存在 → 不动；
2. 同名不同扩展名存在 → 把 URL 改成实际扩展名；
3. 只在其它目录（image-results / translation-temp）存在 → 复制进成品区
   并用实际名字改写 URL；
4. 哪里都没有 → 记下来报告（不静默改坏）。

默认 dry-run，`--apply` 才写库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
_here = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != Path(_here).resolve()]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from db.session import SessionLocal  # noqa: E402
from models.product import Product  # noqa: E402
from services import product_fields  # noqa: E402
from services.warehouse_service import revision_guard  # noqa: E402

EXTS = (".png", ".jpg", ".jpeg", ".webp")
URL_PATTERN = re.compile(
    r"https?://[^\"'\s]*?/tk-product-automation/(?:products|auto-temp)"
    r"/([A-Za-z0-9][A-Za-z0-9_.-]*?)(\.[A-Za-z0-9]+)"
)


def _dirs() -> dict[str, Path]:
    root = Path("/var/www/tk-product-automation")
    auto_raw = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip()
    prod_raw = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip()
    candidates = {
        "auto-temp": Path(auto_raw) if auto_raw else root / "auto-temp",
        "products": Path(prod_raw) if prod_raw else root / "products",
        "results": Path("/var/lib/miaoshou-listing-v2/image-results"),
        "translation-temp": root / "translation-temp",
    }
    return {k: v for k, v in candidates.items() if v.is_dir()}


class Resolver:
    """按 stem 找实际文件，返回可用的成品区名字。"""

    def __init__(self, dirs: dict[str, Path]) -> None:
        self.dirs = dirs
        self.product_dir = dirs.get("products")
        self._cache: dict[str, str] = {}

    def resolve(self, stem: str, want_ext: str) -> tuple[str, str]:
        """返回 (状态, 实际文件名)。状态 ∈ exact / renamed / copied / missing。"""
        key = f"{stem}{want_ext}"
        if key in self._cache:
            return "exact", self._cache[key]
        product_dir = self.product_dir
        if product_dir is not None and (product_dir / key).is_file():
            self._cache[key] = key
            return "exact", key
        # 同名不同扩展
        for directory in self.dirs.values():
            for ext in EXTS:
                name = f"{stem}{ext}"
                if (directory / name).is_file():
                    if directory == product_dir:
                        self._cache[key] = name
                        return "renamed", name
                    # 在别的目录（results / translation-temp / auto-temp）：
                    # 复制进成品区，URL 才能真正对外可用
                    if product_dir is not None:
                        try:
                            shutil.copyfile(directory / name, product_dir / name)
                            os.chmod(product_dir / name, 0o644)
                            self._cache[key] = name
                            return "copied", name
                        except OSError:
                            continue
        return "missing", key


def _rewrite(payload: dict, resolver: Resolver, stats: dict) -> dict:
    """返回改写后的新 payload（**不要就地改**）。

    ## 为什么必须返回新对象而不是原地改（2026-12-02，踩过一次）

    SQLAlchemy 的 JSON 列靠「对象身份 + 相等比较」判断有没有变化。
    如果先 `payload.clear(); payload.update(...)` 再 `product.payload = payload`
    —— 赋回去的还是同一个对象，SQLAlchemy 认为没变，**不会生成 UPDATE**。

    第一版就是就地改的，脚本报告「需要改写 35 件」、提交也返回成功，
    但库里一个字都没变（复查时 `products/1165b5dc....png` 仍是 404 才发现的）。

    仓库里 `admit_automation_results` 里那段 deepcopy 的注释也记着同一个坑。
    """
    text = json.dumps(payload, ensure_ascii=False)

    def swap(match: re.Match[str]) -> str:
        whole, stem, ext = match.group(0), match.group(1), match.group(2)
        status, name = resolver.resolve(stem, ext)
        stats[status] = stats.get(status, 0) + 1
        if status == "exact":
            return whole
        if status == "missing":
            stats.setdefault("missingNames", set()).add(name)
            return whole
        # 保留原目录结构，只换文件名（成品区）
        base = whole.rsplit("/", 1)[0]
        return f"{base}/{name}"

    new_text = URL_PATTERN.sub(swap, text)
    if new_text == text:
        return payload
    return json.loads(new_text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真的改库（默认只报告）")
    args = parser.parse_args()

    dirs = _dirs()
    if "products" not in dirs:
        print("找不到成品区目录", file=sys.stderr)
        return 2
    print("扫描目录：" + ", ".join(f"{k}={v}" for k, v in dirs.items()))
    resolver = Resolver(dirs)

    db = SessionLocal()
    stats: dict = {}
    changed_products = 0
    try:
        for product in db.query(Product).order_by(Product.id).all():
            payload = product.payload if isinstance(product.payload, dict) else {}
            if not payload:
                continue
            updated = _rewrite(payload, resolver, stats)
            if updated is payload:
                continue
            changed_products += 1
            if not args.apply:
                continue
            revision_guard(db, product, None, action="修复图片扩展名")
            product.payload = updated
            derived = product_fields.derived_values(updated)
            product.images = derived["images"]
            product.cover = derived["cover"]
            product.detail_images = derived["detail_images"]
            if (product.automation_result
                    and product.draft_verified_revision is not None):
                product.draft_verified_revision = int(product.revision or 0)
        if args.apply:
            db.commit()
        print("\n=== 地址处理结果 ===")
        print(f"  精确命中     : {stats.get('exact', 0)}")
        print(f"  改扩展名     : {stats.get('renamed', 0)}")
        print(f"  复制进成品区 : {stats.get('copied', 0)}")
        print(f"  彻底找不到   : {stats.get('missing', 0)}")
        missing = sorted(stats.get("missingNames") or [])
        if missing:
            print(f"  找不到样例：{', '.join(missing[:5])}")
        print(f"\n需要改写的商品：{changed_products} 件"
              + ("" if args.apply else "（dry-run，未写库）"))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
