from __future__ import annotations  # noqa: I001
import hashlib
import os
import threading
import re
import logging
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit
from sqlalchemy.orm import Session
logger = logging.getLogger("aohuang.image_store")
_PRIVATE_PREFIXES = (
    "127.", "10.", "192.168.", "169.254.", "0.",
    "172.16.", "172.17.", "172.18.", "172.19.", "172.20.", "172.21.",
    "172.22.", "172.23.", "172.24.", "172.25.", "172.26.", "172.27.",
    "172.28.", "172.29.", "172.30.", "172.31.",
)
MAX_IMAGE_BYTES = 15 * 1024 * 1024
DOWNLOAD_TIMEOUT = 20
_IMAGE_STORE_SLOTS = threading.BoundedSemaphore(4)
OWN_PUBLIC_HINTS = ("aohuang888.com",)
def _is_own_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(hint in host for hint in OWN_PUBLIC_HINTS)
def _is_public_http(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    host = parts.hostname.lower()
    if host in ("localhost", "::1", "[::1]"):
        return False
    return not any(host.startswith(prefix) for prefix in _PRIVATE_PREFIXES)
def _download(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "AOHUANG-ImageStore/1.0"})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:  # noqa: S310
        status = int(getattr(response, "status", 0) or 0)
        if status >= 400:
            raise ValueError(f"HTTP {status}")
        raw = response.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("图片超过 15 MB")
    if not raw:
        raise ValueError("图片内容为空")
    return raw
def _cache_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()
class ImageStore:
    def __init__(self, db: Session | None = None) -> None:
        self._memo: dict[str, str] = {}
        self._db = db
    def persist(self, url: Any) -> tuple[str, str]:
        text = str(url or "").strip()
        if not text:
            return text, "skipped"
        if os.environ.get("AOHUANG_DISABLE_IMAGE_STORE", "").strip() in ("1", "true", "yes"):
            return text, "skipped"
        if not text.startswith(("http://", "https://")):
            return text, "skipped"
        if _is_own_url(text):
            return text, "kept"
        if text in self._memo:
            return self._memo[text], "stored"
        if not _is_public_http(text):
            return text, "skipped"
        try:
            from services import image_upload
            with _IMAGE_STORE_SLOTS:
                raw = _download(text)
                digest = hashlib.sha256(raw).hexdigest()[:32]
                from pathlib import Path  # noqa: I001
                import tempfile
                suffix = ".jpg"
                if raw.startswith(b"\x89PNG"):
                    suffix = ".png"
                elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                    suffix = ".webp"
                tmp = Path(tempfile.gettempdir()) / f"store-{digest}{suffix}"
                if not tmp.exists():
                    tmp.write_bytes(raw)
                public = image_upload.upload_image(tmp, timeout=DOWNLOAD_TIMEOUT)
            self._memo[text] = public
            return public, "stored"
        except Exception as exc:  # noqa: BLE001 - 单张失败不阻断入库
            logger.warning("图片固化失败 url=%s：%s", text[:80], exc)
            return text, "failed"
    def persist_all(self, urls: Any) -> tuple[list[Any], dict[str, int]]:
        stats = {"kept": 0, "stored": 0, "skipped": 0, "failed": 0}
        if not isinstance(urls, list):
            return urls, stats
        out: list[Any] = []
        for item in urls:
            final, status = self.persist(item)
            stats[status] = stats.get(status, 0) + 1
            out.append(final)
        return out, stats
def _drop_dead_detail_image(notes: str, dead_url: str) -> tuple[str, int]:
    if not notes or not dead_url:
        return notes, 0
    escaped = re.escape(dead_url)
    total = 0
    complete = re.compile(
        r"<img\b[^>]*?\bsrc\s*=\s*([\"'])" + escaped + r"\1[^>]*>",
        re.IGNORECASE | re.DOTALL)
    notes, n = complete.subn("", notes)
    total += n
    broken = re.compile(
        r"<img\b[^>]*?\bsrc\s*=\s*([\"']?)" + escaped + r"(?![\w])[^<]*",
        re.IGNORECASE | re.DOTALL)
    notes, n = broken.subn("", notes)
    total += n
    if dead_url in notes:
        notes = notes.replace(dead_url, "")
        total += 1
    return notes, total
def persist_payload_images(payload: dict[str, Any]) -> dict[str, Any]:
    from services import pre_save_check, warehouse_service
    report: dict[str, Any] = {"main": 0, "detail": 0, "sku": 0, "sizeChart": 0,
                              "failed": 0, "stored": 0}
    if not isinstance(payload, dict):
        return report
    store = ImageStore()
    def bump(stats: Mapping[str, int]) -> None:
        report["stored"] += int(stats.get("stored") or 0)
        report["failed"] += int(stats.get("failed") or 0)
    main = payload.get("imgUrls")
    if isinstance(main, list) and main:
        kept_main: list[Any] = []
        for url in main:
            final, status = store.persist(url)
            if status == "stored":
                report["stored"] += 1
                report["main"] += 1
            elif status == "failed":
                report["failed"] += 1
                report["droppedMain"] = int(report.get("droppedMain") or 0) + 1
                continue
            kept_main.append(final)
        payload["imgUrls"] = kept_main
    notes = payload.get("notes")
    if isinstance(notes, str) and notes:
        detail_urls = pre_save_check.extract_detail_image_urls(notes)
        if detail_urls:
            new_notes = notes
            stored = 0
            dropped = 0
            for old in dict.fromkeys(detail_urls):
                final, status = store.persist(old)
                if status == "stored" and final != old:
                    new_notes = new_notes.replace(old, final)
                    stored += 1
                elif status == "failed":
                    report["failed"] += 1
                    new_notes, hits = _drop_dead_detail_image(new_notes, old)
                    dropped += hits
            if stored or dropped:
                payload["notes"] = new_notes
                report["detail"] = stored
                report["stored"] += stored
                if dropped:
                    report["dropped"] = dropped
    try:
        sku_sources = warehouse_service.sku_image_sources(payload)
    except Exception:  # noqa: BLE001
        sku_sources = []
    if sku_sources:
        replacements: dict[str, str] = {}
        cleared: set[str] = set()
        for source in sku_sources:
            old = str(source.get("url") or "")
            final, status = store.persist(old)
            if status == "stored" and final != old:
                replacements[old] = final
                report["sku"] += 1
                report["stored"] += 1
            elif status == "failed":
                report["failed"] += 1
                replacements[old] = ""
                cleared.add(old)
                report["droppedSku"] = int(report.get("droppedSku") or 0) + 1
        if replacements:
            try:
                payload["skuPropertyList"] = warehouse_service.rewrite_sku_image_urls(
                    payload.get("skuPropertyList"), replacements)
            except Exception as exc:  # noqa: BLE001
                logger.warning("SKU 图地址替换失败：%s", exc)
        if cleared:
            dead_slots: list[str] = []
            for prop in (payload.get("skuPropertyList") or []):
                if not isinstance(prop, dict):
                    continue
                name = str(prop.get("attrNameCn") or prop.get("attrName")
                           or prop.get("propName") or "").strip()
                for value in (prop.get("attrValueList") or []):
                    if not isinstance(value, dict):
                        continue
                    label = str(value.get("attrValue") or "").strip()
                    if label:
                        dead_slots.append(f"{name}|{label}")
            payload["_droppedSkuImages"] = dead_slots
    chart = payload.get("sizeChart")
    if isinstance(chart, str) and chart.startswith(("http://", "https://")):
        final, status = store.persist(chart)
        if status == "stored" and final != chart:
            payload["sizeChart"] = final
            report["sizeChart"] = 1
            report["stored"] += 1
        elif status == "failed":
            report["failed"] += 1
    if report["stored"] or report["failed"]:
        logger.info("商品图片固化 已存=%s 失败=%s 明细=%s",
                    report["stored"], report["failed"],
                    {k: report[k] for k in ("main", "detail", "sku", "sizeChart")})
    return report
