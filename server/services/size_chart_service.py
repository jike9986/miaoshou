from __future__ import annotations
import ipaddress
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit
from sqlalchemy import (
    JSON,
    Column,
    Float,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy import (
    delete as sql_delete,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from core import errors
from core.utils import clean_text, now_ts
from db.session import Base
from db.session import engine as default_engine
TABLE_NAME = "size_charts"
MAX_CHARTS = 500
NAME_MAX_LENGTH = 128
SITE_MAX_LENGTH = 8
URL_MAX_LENGTH = 2048
size_charts = Table(
    TABLE_NAME,
    Base.metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(NAME_MAX_LENGTH), nullable=False),
    Column("site", String(SITE_MAX_LENGTH), nullable=False, default=""),
    Column("url", Text, nullable=False),
    Column("content_json", JSON, nullable=True),
    Column("created_at", Float, nullable=False, default=now_ts),
    Column("updated_at", Float, nullable=False, default=now_ts),
    UniqueConstraint("name", "site", name="uq_size_charts_name_site"),
    extend_existing=True,
)
_ready_engines: dict[int, Any] = {}
def ensure_table(bind: Any = None) -> None:
    target = bind if bind is not None else default_engine
    owner = getattr(target, "engine", target)
    key = id(owner)
    if key in _ready_engines:
        return
    size_charts.create(target, checkfirst=True)
    _ready_engines[key] = owner
def _ensure(db: Session) -> None:
    ensure_table(db.get_bind())
def _validate_name(value: Any) -> str:
    text = clean_text(value)
    if not text:
        raise errors.validation("尺寸表名称不能为空", field="name")
    if len(text) > NAME_MAX_LENGTH:
        raise errors.validation(f"尺寸表名称不能超过 {NAME_MAX_LENGTH} 个字符",
                                field="name", value=len(text))
    return text
def _validate_site(value: Any) -> str:
    text = clean_text(value).upper()
    if not text:
        return ""
    if len(text) > SITE_MAX_LENGTH or not text.isalnum():
        raise errors.validation("站点代码无效（例如 MY / SG / TH）",
                                field="site", value=value)
    return text
def _url_shape(value: Any) -> tuple[str, Any]:
    text = clean_text(value)
    if not text:
        raise errors.validation("尺寸表图片地址不能为空", field="url")
    if len(text) > URL_MAX_LENGTH:
        raise errors.validation(f"图片地址不能超过 {URL_MAX_LENGTH} 个字符",
                                field="url", value=len(text))
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise errors.validation("尺寸表地址必须是 http(s) 图片链接",
                                field="url", value=text)
    return text, parts
def _validate_url(value: Any) -> str:
    return _url_shape(value)[0]
_LOCAL_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost",
                    "metadata.google.internal", "instance-data"}
def _is_internal_host(host: str) -> bool:
    name = host.casefold().strip("[]").rstrip(".")
    if not name:
        return True
    if name in _LOCAL_HOSTNAMES or name.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return _is_internal_address(address)
def _is_internal_address(address: Any) -> bool:
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )
def _validate_remote_url(value: Any) -> str:
    text, parts = _url_shape(value)
    if parts.username or parts.password:
        raise errors.validation("尺寸表地址不能带账号密码", field="url")
    if _is_internal_host(parts.hostname or ""):
        raise errors.validation("尺寸表地址不能是本机 / 内网地址", field="url")
    return text
_SNIFF_BYTES = 12
MIME_LABELS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WebP",
}
def sniff_image_type(raw: bytes) -> str:
    head = raw[:_SNIFF_BYTES]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""
def mime_label(mime: str) -> str:
    text = clean_text(mime).lower()
    if not text:
        return "未知"
    return MIME_LABELS.get(text, text)
def check_content_type(raw: bytes, content_type: Any) -> str:
    declared = clean_text(content_type).split(";", 1)[0].strip().lower()
    actual = sniff_image_type(raw)
    if not actual:
        raise errors.unprocessable(
            f"文件类型与声明不一致：声明 {mime_label(declared)}，实际 未知格式",
            declared=declared or None, actual=None)
    if not declared:
        return actual
    if declared == "image/jpg":
        declared = "image/jpeg"
    if declared != actual:
        raise errors.unprocessable(
            f"文件类型与声明不一致：声明 {mime_label(declared)}，"
            f"实际 {mime_label(actual)}",
            declared=declared, actual=actual)
    return actual
def _validate_content(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise errors.validation("contentJson 必须是 JSON 对象 / 数组 / 文本",
                                field="contentJson")
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        import json
        try:
            return json.loads(value)
        except ValueError:
            raise errors.validation("contentJson 不是合法 JSON 文本",
                                    field="contentJson") from None
    raise errors.validation("contentJson 必须是 JSON 对象 / 数组 / 文本",
                            field="contentJson")
def serialize(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name or "",
        "site": row.site or "",
        "url": row.url or "",
        "contentJson": row.content_json,
        "createdAt": row.created_at,
        "updatedAt": row.updated_at,
    }
def _ordered(db: Session, site: str | None = None) -> list[Any]:
    stmt = select(size_charts).order_by(size_charts.c.updated_at.desc(),
                                        size_charts.c.id.desc())
    if site is not None:
        stmt = stmt.where(size_charts.c.site == site)
    return list(db.execute(stmt).all())
def _sites(db: Session) -> list[str]:
    rows = db.execute(
        select(size_charts.c.site).distinct().order_by(size_charts.c.site.asc())
    ).all()
    return [str(row[0] or "") for row in rows]
def default_url(db: Session, operator_id: int | None = None) -> str:
    from services import setting_service
    url = ""
    try:
        defaults = setting_service.workflow_defaults(db, operator_id=operator_id)
        url = clean_text(defaults.get("sizeChartUrl"))
    except Exception:  # noqa: BLE001 - 设置读坏不该让整个尺码图库 500
        url = ""
    if not url:
        try:
            from models.setting import DEFAULT_SETTINGS, WORKFLOW_DEFAULTS_KEY
            shipped = DEFAULT_SETTINGS.get(WORKFLOW_DEFAULTS_KEY) or {}
            url = clean_text(shipped.get("sizeChartUrl"))
        except Exception:  # noqa: BLE001 - 常量缺失同样不该挡住读接口
            url = ""
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return url
def list_charts(db: Session, *, site: Any = None) -> dict[str, Any]:
    _ensure(db)
    wanted = _validate_site(site) if site not in (None, "") else None
    rows = _ordered(db, wanted)
    items = [serialize(row) for row in rows]
    return {
        "items": items,
        "charts": items,
        "total": len(items),
        "sites": _sites(db),
        "defaultUrl": default_url(db),
    }
def get_chart(db: Session, chart_id: Any) -> Any:
    _ensure(db)
    text = str(chart_id or "").strip()
    if not text.isdigit():
        raise errors.validation("尺寸表 id 必须是数字", field="id", value=chart_id)
    row = db.execute(
        select(size_charts).where(size_charts.c.id == int(text))
    ).first()
    if row is None:
        raise errors.not_found(f"尺寸表 {text} 不存在", id=text)
    return row
def detail(db: Session, chart_id: Any) -> dict[str, Any]:
    return {"chart": serialize(get_chart(db, chart_id))}
def _assert_unique(db: Session, name: str, site: str,
                   *, exclude_id: int | None = None) -> None:
    stmt = select(size_charts.c.id).where(
        size_charts.c.site == site,
        func.lower(size_charts.c.name) == name.lower(),
    )
    if exclude_id is not None:
        stmt = stmt.where(size_charts.c.id != exclude_id)
    if db.execute(stmt).first() is not None:
        label = f"{name}（{site or '通用'}）"
        raise errors.duplicate_name(f"尺寸表「{label}」已存在", name=name, site=site)
def create(db: Session, *, name: Any, url: Any, site: Any = None,
           content_json: Any = None) -> dict[str, Any]:
    _ensure(db)
    text = _validate_name(name)
    code = _validate_site(site)
    link = _validate_url(url)
    content = _validate_content(content_json)
    total = db.execute(select(func.count()).select_from(size_charts)).scalar_one()
    if int(total or 0) >= MAX_CHARTS:
        raise errors.validation(f"尺寸表最多保存 {MAX_CHARTS} 条，请先删除不用的",
                                field="name", value=int(total))
    _assert_unique(db, text, code)
    stamp = now_ts()
    try:
        db.execute(size_charts.insert().values(
            name=text, site=code, url=link, content_json=content,
            created_at=stamp, updated_at=stamp))
        db.flush()
    except IntegrityError:
        db.rollback()
        raise errors.duplicate_name(f"尺寸表「{text}」已存在", name=text,
                                    site=code) from None
    row = db.execute(
        select(size_charts).where(size_charts.c.site == code,
                                  func.lower(size_charts.c.name) == text.lower())
    ).first()
    return {"chart": serialize(row), "items": list_charts(db)["items"]}
def remember_url(db: Session, *, url: Any, name: Any = None,
                 site: Any = None) -> dict[str, Any]:
    _ensure(db)
    link = _validate_remote_url(url)
    raw_name = clean_text(name)
    label = _validate_name(raw_name) if raw_name else _name_from_url(link)
    code = _validate_site(site)
    existing = db.execute(
        select(size_charts).where(size_charts.c.site == code,
                                  func.lower(size_charts.c.name) == label.lower())
    ).first()
    if existing is None:
        return create(db, name=label, url=link, site=code,
                      content_json={"mime": "", "bytes": 0, "source": "url"})
    fresh = update(db, existing.id, {"url": link})
    row = db.execute(
        select(size_charts).where(size_charts.c.id == int(existing.id))
    ).first()
    return {"chart": serialize(row), "items": fresh["items"], "replaced": True}
def _name_from_url(url: str) -> str:
    import os
    from urllib.parse import unquote
    tail = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    stem = os.path.splitext(tail)[0]
    label = clean_text(stem)[:NAME_MAX_LENGTH]
    return label or "默认尺码图"
def update(db: Session, chart_id: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    _ensure(db)
    row = get_chart(db, chart_id)
    if not body:
        raise errors.validation("至少提供一个要修改的字段（name / site / url / contentJson）")
    values: dict[str, Any] = {}
    if "name" in body:
        values["name"] = _validate_name(body.get("name"))
    if "site" in body:
        values["site"] = _validate_site(body.get("site"))
    if "url" in body:
        values["url"] = _validate_url(body.get("url"))
    if "contentJson" in body:
        values["content_json"] = _validate_content(body.get("contentJson"))
    new_name = str(values.get("name", row.name))
    new_site = str(values.get("site", row.site or ""))
    _assert_unique(db, new_name, new_site, exclude_id=int(row.id))
    values["updated_at"] = now_ts()
    try:
        db.execute(size_charts.update()
                   .where(size_charts.c.id == int(row.id))
                   .values(**values))
        db.flush()
    except IntegrityError:
        db.rollback()
        raise errors.duplicate_name(f"尺寸表「{new_name}」已存在", name=new_name,
                                    site=new_site) from None
    fresh = get_chart(db, chart_id)
    return {"chart": serialize(fresh), "items": list_charts(db)["items"]}
def delete(db: Session, chart_id: Any) -> dict[str, Any]:
    _ensure(db)
    row = get_chart(db, chart_id)
    chart = serialize(row)
    db.execute(sql_delete(size_charts).where(size_charts.c.id == int(row.id)))
    db.flush()
    return {
        "deleted": True,
        "id": chart["id"],
        "name": chart["name"],
        "site": chart["site"],
        "url": chart["url"],
        "imageKept": True,
        "items": list_charts(db)["items"],
    }
def delete_by_url(db: Session, url: Any) -> dict[str, Any]:
    _ensure(db)
    link = clean_text(url)
    if not link:
        raise errors.validation("请选择要删除的尺码图", field="url")
    fallback = default_url(db)
    if fallback and link == fallback:
        raise errors.validation("项目默认尺码图不能删除", field="url", value=link)
    rows = list(db.execute(
        select(size_charts).where(size_charts.c.url == link)
        .order_by(size_charts.c.id.asc())
    ).all())
    if not rows:
        raise errors.not_found("尺码图库里没有这条地址", url=link)
    db.execute(sql_delete(size_charts).where(size_charts.c.url == link))
    db.flush()
    return {
        "deleted": True,
        "id": str(rows[0].id) if len(rows) == 1 else None,
        "name": rows[0].name or "",
        "site": rows[0].site or "",
        "url": link,
        "count": len(rows),
        "imageKept": True,
        "items": list_charts(db)["items"],
    }
def _pick_default(rows: list[Any]) -> Any:
    for row in rows:
        content = row.content_json
        if isinstance(content, dict) and content.get("default") is True:
            return row
    return rows[0] if rows else None
def resolve_for_site(db: Session, site: Any = None,
                     operator_id: int | None = None) -> dict[str, Any]:
    _ensure(db)
    wanted = _validate_site(site)
    rows = _ordered(db, wanted) if wanted else []
    if not rows:
        rows = _ordered(db, "")
    chart = _pick_default(rows)
    if chart is not None:
        return {
            "site": wanted,
            "url": chart.url or "",
            "name": chart.name or "",
            "chartId": str(chart.id),
            "source": "local",
        }
    fallback = default_url(db, operator_id=operator_id)
    if fallback:
        return {"site": wanted, "url": fallback, "name": "", "chartId": None,
                "source": "settings"}
    return {"site": wanted, "url": "", "name": "", "chartId": None, "source": "none"}
