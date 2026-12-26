from __future__ import annotations
import contextlib
import json
import os
import tempfile
from typing import Any
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field
from api.deps import (
    DbSession,
    OperatorDep,
    OptionalOperatorDep,
    require_permission,
    require_writable,
)
from core import errors
from schemas.common import CamelModel
from services import audit_service, image_upload, operator_service, size_chart_service
router = APIRouter(prefix="/size-charts", tags=["尺寸表"])
class SizeChartCreate(CamelModel):
    name: str = Field(max_length=128)
    url: str = Field(max_length=2048)
    site: str | None = Field(default=None, max_length=8)
    content_json: Any = None
class SizeChartPatch(CamelModel):
    name: str | None = Field(default=None, max_length=128)
    url: str | None = Field(default=None, max_length=2048)
    site: str | None = Field(default=None, max_length=8)
    content_json: Any = None
@router.get("", summary="尺寸表列表（可按站点过滤）")
def list_size_charts(db: DbSession, operator: OptionalOperatorDep,
                     site: str | None = None) -> dict[str, Any]:
    result = size_chart_service.list_charts(db, site=site)
    result["defaultUrl"] = size_chart_service.default_url(
        db, operator_id=(operator.id if operator is not None and
                         operator_service.role_of(operator) == operator_service.ROLE_MEMBER
                         else None))
    return result
@router.post("/upload", status_code=201, summary="上传本地尺码图到图床并登记",
             dependencies=[require_permission("process")])
async def upload_size_chart(
    request: Request,
    db: DbSession,
    name: str | None = Query(default=None, max_length=128),
    site: str | None = Query(default=None, max_length=8),
) -> Any:
    require_writable(db)
    length_header = request.headers.get("content-length")
    if length_header:
        try:
            declared_length = int(length_header)
        except ValueError:
            raise errors.validation("请求长度不正确", field="Content-Length") from None
        if declared_length < 0:
            raise errors.validation("请求长度不正确", field="Content-Length")
        if (declared_length > image_upload.SIZE_CHART_UPLOAD_LIMIT
                and request.headers.get("content-type", "")
                .split(";", 1)[0].strip().lower() != "application/json"):
            raise errors.validation("尺码图须为不超过 8 MB 的图片", field="body")
    raw = await request.body()
    if not raw:
        raise errors.validation("图片文件为空", field="body")
    declared_type = request.headers.get("content-type", "")
    is_json_body = declared_type.split(";", 1)[0].strip().lower() == "application/json"
    if len(raw) > image_upload.SIZE_CHART_UPLOAD_LIMIT and not is_json_body:
        raise errors.validation("尺码图须为不超过 8 MB 的图片", field="body")
    if is_json_body:
        try:
            payload = json.loads(raw)
        except ValueError:
            raise errors.validation("请求体不是合法 JSON", field="body") from None
        if not isinstance(payload, dict) or not payload.get("url"):
            raise errors.validation("请提供图片地址（url）或上传图片文件", field="url")
        result = size_chart_service.remember_url(
            db,
            url=payload.get("url"),
            name=name or payload.get("name"),
            site=site or payload.get("site"),
        )
        db.commit()
        return JSONResponse(status_code=201, content=result)
    actual_type = size_chart_service.check_content_type(raw, declared_type)
    try:
        mime, extension = image_upload.image_type(raw)
    except image_upload.ImageUploadError as exc:
        raise errors.validation(str(exc), field="body") from exc
    if not mime:
        raise errors.validation("请选择 PNG、JPEG 或 WebP 图片", field="body")
    label = name or _name_from_header(request)
    if not label:
        raise errors.validation("请填写尺寸表名称", field="name")
    with tempfile.NamedTemporaryFile(suffix="." + extension, delete=False) as tmp:
        tmp.write(raw)
    try:
        try:
            url = image_upload.upload_image(tmp.name)
        except image_upload.ImageUploadError as exc:
            raise errors.validation(str(exc), field="body") from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp.name)
    result = size_chart_service.create(
        db,
        name=label,
        url=url,
        site=site,
        content_json={"mime": actual_type, "bytes": len(raw)},
    )
    db.commit()
    return result
def _name_from_header(request: Request) -> str:
    from urllib.parse import unquote
    raw = unquote(request.headers.get("x-file-name", "")).strip()
    if not raw:
        return ""
    base = raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return stem.strip()[:128]
@router.get("/resolve", summary="取该站点该用的尺寸表地址")
def resolve_size_chart(db: DbSession, operator: OptionalOperatorDep,
                       site: str | None = None) -> dict[str, Any]:
    return size_chart_service.resolve_for_site(
        db, site, operator_id=(operator.id if operator is not None and
                               operator_service.role_of(operator)
                               == operator_service.ROLE_MEMBER else None))
@router.get("/{chart_id}", summary="尺寸表详情")
def size_chart_detail(chart_id: str, db: DbSession) -> dict[str, Any]:
    return size_chart_service.detail(db, chart_id)
@router.post("", status_code=201, summary="新建尺寸表",
             dependencies=[require_permission("process")])
def create_size_chart(payload: SizeChartCreate, db: DbSession,
                      operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="size_chart",
                             target_id=str(payload.name or "")[:64]):
        result = size_chart_service.create(
            db, name=payload.name, url=payload.url, site=payload.site,
            content_json=payload.content_json)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="size_chart",
                         target_id=str((result or {}).get("id") or ""),
                         detail={"verb": "size_chart.create",
                                 "name": str(payload.name or "")[:64],
                                 "site": str(payload.site or "")[:16]})
    db.commit()
    return result
@router.patch("/{chart_id}", summary="改名 / 换图 / 换站点",
              dependencies=[require_permission("process")])
def patch_size_chart(chart_id: str, payload: SizeChartPatch, db: DbSession,
                     operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(exclude_unset=True, by_alias=False)
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="size_chart", target_id=str(chart_id)):
        result = size_chart_service.update(db, chart_id, body)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="size_chart", target_id=str(chart_id),
                         detail={"verb": "size_chart.patch",
                                 "fields": sorted(body)})
    db.commit()
    return result
@router.delete("/{chart_id}", summary="删除尺寸表（只忘书签，图片保留）",
               dependencies=[require_permission("process")])
def delete_size_chart(chart_id: str, db: DbSession,
                      operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="size_chart", target_id=str(chart_id)):
        result = size_chart_service.delete(db, chart_id)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="size_chart", target_id=str(chart_id),
                         detail={"verb": "size_chart.delete"})
    db.commit()
    return result
@router.delete("", summary="按地址删除尺寸表（老版 delete-size-chart 形态）",
               dependencies=[require_permission("process")])
async def delete_size_chart_by_url(request: Request, db: DbSession,
                                   operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    payload: Any = None
    url = request.query_params.get("url")
    if not url:
        raw = await request.body()
        if raw:
            try:
                payload = json.loads(raw)
            except ValueError:
                raise errors.validation("请求体不是合法 JSON", field="url") from None
            if isinstance(payload, dict):
                url = payload.get("url")
    if not url:
        raise errors.validation("请选择要删除的尺码图", field="url")
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="size_chart", target_id=str(url)[:64]):
        result = size_chart_service.delete_by_url(db, url)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="size_chart", target_id=str(url)[:64],
                         detail={"verb": "size_chart.delete_by_url"})
    db.commit()
    return result
