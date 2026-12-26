from __future__ import annotations
import logging
import threading
from services.miaoshou import MiaoshouClient
logger = logging.getLogger("aohuang.warehouse")
_lock = threading.Lock()
_cache: dict[tuple[int, int], str] = {}
def cached_warehouse_id(client: MiaoshouClient, shop_id: int) -> str:
    key = (id(client), int(shop_id))
    with _lock:
        hit = _cache.get(key)
    if hit:
        return hit
    from services import carrier_service
    value = carrier_service.target_warehouse_id(client, int(shop_id))
    with _lock:
        _cache[key] = value
    logger.info("仓库 ID 已缓存 shop=%s warehouse=%s", shop_id, value)
    return value
def clear() -> None:
    with _lock:
        _cache.clear()
