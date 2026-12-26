from __future__ import annotations
from typing import Any
from services import product_service
def derived_values(payload: Any) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    images = product_service.main_images(data)
    return {
        "images": images,
        "cover": images[0] if images else "",
        "detail_images": product_service.detail_images(data),
        "sku_properties": product_service.sku_properties(data),
    }
def sync_derived_fields(product: Any) -> bool:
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
    sync_derived_fields(product)
    return product
