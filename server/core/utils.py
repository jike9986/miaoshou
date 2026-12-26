from __future__ import annotations
import hashlib
import re
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit
_ID_SAFE = re.compile(r"[^0-9A-Za-z_.:-]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+")
_EMAIL_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
def is_valid_email_address(value: str) -> bool:
    if not value or len(value) > 254 or value.count("@") != 1:
        return False
    local, domain = value.rsplit("@", 1)
    if (not local or len(local) > 64 or not domain or len(domain) > 253
            or local.startswith(".") or local.endswith(".") or ".." in local
            or not _EMAIL_LOCAL.fullmatch(local)):
        return False
    labels = domain.split(".")
    return (len(labels) >= 2
            and all(len(label) <= 63 and _EMAIL_DOMAIN_LABEL.fullmatch(label)
                    for label in labels))
def now_ts() -> float:
    return round(time.time(), 3)
def to_ts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return round(value.timestamp(), 3)
    if isinstance(value, date):
        return round(datetime(value.year, value.month, value.day).timestamp(), 3)
    return None
def from_ts(value: Any) -> datetime | None:
    stamp = to_ts(value)
    if stamp is None:
        return None
    return datetime.fromtimestamp(stamp)
def clock_text(value: Any) -> str:
    moment = from_ts(value)
    if moment is None:
        return ""
    return moment.strftime("%H:%M:%S")
def money(value: Any) -> str | None:
    if value in (None, "", False):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite():
        return None
    return str(number.quantize(Decimal("0.01")))
def to_decimal(value: Any) -> Decimal | None:
    if value in (None, "", False):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None
def to_int(value: Any) -> int | None:
    if value in (None, "", False):
        return None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None
def first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, str):
            if value.strip():
                return value.strip()
        elif isinstance(value, (int, float)) and value != 0:
            return str(value).strip()
    return ""
def clean_text(value: Any, limit: int = 0) -> str:
    text = value.strip() if isinstance(value, str) else ""
    text = _CONTROL.sub("", text)
    if limit and len(text) > limit:
        text = text[:limit]
    return text
def image_url(value: Any) -> str:
    if isinstance(value, str):
        return value if urlsplit(value).scheme in {"http", "https"} else ""
    if isinstance(value, Mapping):
        for key in ("url", "imgUrl", "imageUrl", "src", "mainImgUrl", "mainImageUrl"):
            found = image_url(value.get(key))
            if found:
                return found
        return ""
    if isinstance(value, (list, tuple)):
        for entry in value:
            found = image_url(entry)
            if found:
                return found
    return ""
def image_urls(value: Any, *, limit: int = 0) -> list[str]:
    found: list[str] = []
    if isinstance(value, (list, tuple)):
        for entry in value:
            candidate = image_url(entry)
            if candidate and candidate not in found:
                found.append(candidate)
    elif value:
        candidate = image_url(value)
        if candidate:
            found.append(candidate)
    if limit:
        found = found[:limit]
    return found
_DETAIL_IMG = re.compile(r"""<img[^>]+src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
def detail_image_urls(notes: Any, *, limit: int = 0) -> list[str]:
    if not isinstance(notes, str) or not notes:
        return []
    urls: list[str] = []
    for match in _DETAIL_IMG.finditer(notes):
        src = match.group(1).strip()
        if urlsplit(src).scheme in {"http", "https"} and src not in urls:
            urls.append(src)
    if limit:
        urls = urls[:limit]
    return urls
def redact(text: str, secrets: Iterable[str] = ()) -> str:
    out = str(text or "")
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 4 and secret in out:
            out = out.replace(secret, "***")
    out = re.sub(r"(?i)bearer\s+[^\s,;\"']+", "Bearer ***", out)
    return re.sub(r"(?i)(app_?secret[\"']?\s*[:=]\s*)[^\s,;\"'}]+", r"\1***", out)
def new_request_id() -> str:
    return "req_" + uuid.uuid4().hex[:26]
def new_batch_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"
def product_key(detail_id: Any, shop_id: Any) -> str:
    return f"{clean_text(str(detail_id))}:{clean_text(str(shop_id))}"
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
def image_job_id(raw: bytes, model: str, prompt: str, size: str) -> str:
    digest = hashlib.sha256()
    digest.update(raw)
    digest.update((model + prompt + size).encode("utf-8"))
    return digest.hexdigest()
def safe_filename(name: str, default: str = "file") -> str:
    cleaned = _ID_SAFE.sub("_", str(name or "")).strip("._")
    return cleaned or default
def as_id_str(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)
