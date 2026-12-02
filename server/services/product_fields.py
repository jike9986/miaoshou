"""派生展示字段与 payload 的同步（2026-12-01）。

## 事故

负责人：「为什么我在成品仓库点击进去商品详情图片不是有吗为什么看不到」。

255 件商品（全部属罗蔓账号）出现「详情页有图、列表页看不到」：

    payload.imgUrls  = 9 张           ← 详情页读这个，有图
    product.images   = []            ← 列表页读这个，空的
    product.cover    = ""

## 根因

`products` 表里图片存了两份：

  · **真身**：`payload` JSON 里的 `imgUrls` / `notes` / `skuPropertyList`
  · **派生缓存**：`images` / `cover` / `detail_images` 这些独立列

派生列本该由 `payload` 算出来，但代码里是**逐个赋值点手工同步**的
（`warehouse_service` 两处、`warehouse.py` 一处，各自带前置条件）。
只要有一条写入路径改了 payload 却忘了同步派生列，两边就永久不一致 ——
列表页读派生列（空），详情页读 payload（有图），用户看到的就是
「明明有图却显示不出来」。

## 做法

不再依赖各调用点自觉，提供 `sync_derived_fields(product)` 做唯一入口，
并在**读列表时兜底修复**：发现派生列和 payload 不一致就当场算一遍
（内存里改了不额外写库，下次正常保存时自然落库）。

这样即使以后又新增了「只改 payload 忘了同步」的写入点，用户也看不到
不一致的中间状态。
"""
from __future__ import annotations

from typing import Any

from services import product_service


def derived_values(payload: Any) -> dict[str, Any]:
    """按 payload 算出一组派生展示字段。纯函数，不改对象。"""
    data = payload if isinstance(payload, dict) else {}
    images = product_service.main_images(data)
    return {
        "images": images,
        "cover": images[0] if images else "",
        "detail_images": product_service.detail_images(data),
        "sku_properties": product_service.sku_properties(data),
    }


def sync_derived_fields(product: Any) -> bool:
    """把派生展示字段对齐到 payload。返回是否发生了改动。

    只动内存里的属性，不 commit —— 调用方按自己的事务节奏落库。
    """
    if product is None:
        return False
    want = derived_values(getattr(product, "payload", None))
    changed = False
    for field, value in want.items():
        if getattr(product, field, None) != value:
            setattr(product, field, value)
            changed = True
    return changed


def ensure_derived_fields(product: Any) -> Any:
    """读路径兜底：派生列与 payload 不一致时当场修正（内存态）。

    **只修内存、不写库**。理由是读接口不该做写操作（会破坏只读语义、
    也可能把并发写覆盖掉）。下一次任何正常保存都会把正确值落库。
    """
    sync_derived_fields(product)
    return product
