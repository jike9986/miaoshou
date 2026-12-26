from __future__ import annotations
import logging
from typing import Any, Mapping  # noqa: UP035
from services.miaoshou import MiaoshouClient, MiaoshouError
logger = logging.getLogger("aohuang.common_box")
ATTR_ID_COLOR = "100000"
ATTR_ID_SIZE = "100007"
def build_common_body(payload: Mapping[str, Any]) -> dict[str, Any]:
    src = dict(payload or {})
    keep = (
        "title", "oriTitle", "cid", "site", "imgUrls", "notes", "weight",
        "packageLength", "packageWidth", "packageHeight",
        "isCodOpen", "deliveryOptionSetType", "sizeChart", "sizeChartType",
        "brandId", "productAttributes", "skuPropertyList", "skuMap",
        "manufacturerIds", "productCertifications", "responsiblePersonIds",
        "editModel",
    )
    cleaned = {key: src[key] for key in keep if key in src}
    cleaned["site"] = str(cleaned.get("site") or "MY")
    for junk in ("brandName", "categoryName", "shopId"):
        cleaned.pop(junk, None)
    props: list[dict[str, Any]] = []
    color_prop: dict[str, Any] | None = None
    size_prop: dict[str, Any] | None = None
    for prop in (src.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        name = str(prop.get("attrName") or prop.get("propName") or "").strip()
        lower = name.lower()
        is_size = ("saiz" in lower or "尺码" in name or "尺寸" in name)
        attr_id = str(prop.get("attrId") or "").strip() or (
            ATTR_ID_SIZE if is_size else ATTR_ID_COLOR)
        entry: dict[str, Any] = {
            "attrId": attr_id,
            "attrName": name or ("Saiz" if is_size else "Warna"),
            "attrValueList": [],
        }
        for av in (prop.get("attrValueList") or []):
            if not isinstance(av, Mapping):
                continue
            label = str(av.get("attrValue") or "").strip()
            if not label:
                continue
            img = str(av.get("imgUrl") or av.get("imageUrl")
                      or (av.get("imgUrls") or [None])[0] or "")
            entry["attrValueList"].append({
                "attrValueId": str(av.get("attrValueId") or "").strip(),
                "attrValue": label,
                "imgUrl": img,
            })
        if not entry["attrValueList"]:
            continue
        if is_size:
            size_prop = entry
        else:
            color_prop = entry
        props.append(entry)
    cleaned["skuPropertyList"] = props
    id_to_name: dict[str, str] = {}
    dim_ids: list[set[str]] = []
    for prop in props:
        ids: set[str] = set()
        for av in prop["attrValueList"]:
            vid = str(av.get("attrValueId") or "")
            label = str(av.get("attrValue") or "")
            if vid:
                ids.add(vid)
            if vid and label:
                id_to_name[vid] = label
        dim_ids.append(ids)
    old_map = src.get("skuMap") or {}
    new_map: dict[str, Any] = {}
    if isinstance(old_map, Mapping):
        for key, sku in old_map.items():
            if not isinstance(sku, Mapping):
                continue
            parts = [x.strip() for x in str(key).split(";") if x.strip()]
            ordered: list[str] = []
            leftover = list(parts)
            for ids in dim_ids:
                found = None
                for part in leftover:
                    if part in ids:
                        found = part
                        break
                if found is not None:
                    ordered.append(found)
                    leftover.remove(found)
            ordered.extend(leftover)
            names = [id_to_name.get(p, p) for p in ordered]
            entry = dict(sku)
            if not entry.get("price"):
                entry["price"] = entry.get("priceIncludeVat") or "0"
            if not entry.get("priceIncludeVat"):
                entry["priceIncludeVat"] = str(entry.get("price") or "0")
            entry.pop("shopIdToWarehouseIdAndStockMap", None)
            new_map[";" + ";".join(names) + ";"] = entry
    cleaned["skuMap"] = new_map
    active_skus = [v for v in new_map.values()
                   if isinstance(v, Mapping) and str(v.get("isDelete", "0")) != "1"]
    if active_skus:
        myr_prices = []
        cny_origin = None
        for sku in active_skus:
            try:
                value = float(sku.get("price") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                myr_prices.append(value)
            if cny_origin is None:
                try:
                    origin_value = float(sku.get("originPrice") or 0)
                except (TypeError, ValueError):
                    origin_value = 0
                if origin_value > 0:
                    cny_origin = origin_value
        if myr_prices:
            cleaned.setdefault("price", str(min(myr_prices)))
            cleaned.setdefault("priceIncludeVat", str(min(myr_prices)))
        if cny_origin is not None:
            cleaned["originPrice"] = str(cny_origin)
    def build_axis(prop: Mapping[str, Any] | None) -> dict[str, Any]:
        axis: dict[str, Any] = {}
        if not isinstance(prop, Mapping):
            return axis
        for av in prop.get("attrValueList") or []:
            label = str(av.get("attrValue") or "").strip()
            if not label:
                continue
            img = str(av.get("imgUrl") or "")
            axis[label] = {"name": label, "imgUrl": img,
                           "imgUrls": [img] if img else []}
        return axis
    if color_prop is not None:
        cleaned["colorMap"] = build_axis(color_prop)
        cleaned["colorPropName"] = str(color_prop.get("attrName") or "Warna")
    if size_prop is not None:
        cleaned["sizeMap"] = build_axis(size_prop)
        cleaned["sizePropName"] = str(size_prop.get("attrName") or "Saiz")
    return cleaned
def push_products_to_common_box(client: MiaoshouClient,
                                payloads: list[Mapping[str, Any]],
                                *,
                                progress=None) -> dict[str, Any]:
    ok = 0
    fail = 0
    results: list[dict[str, Any]] = []
    for index, payload in enumerate(payloads, 1):
        body = build_common_body(payload)
        title = str(payload.get("title") or "")[:40]
        try:
            resp = client.add_common_box_detail(body)
            data = resp.get("data") or {}
            detail_id = (data.get("commonCollectBoxDetailId")
                         or data.get("detailId") or "")
            ok += 1
            results.append({"index": index, "detailId": str(detail_id),
                            "title": title, "status": "ok"})
        except MiaoshouError as exc:
            fail += 1
            results.append({"index": index, "title": title,
                            "status": "fail", "reason": str(exc)[:120]})
        except Exception as exc:  # noqa: BLE001
            fail += 1
            results.append({"index": index, "title": title,
                            "status": "fail",
                            "reason": "%s: %s" % (type(exc).__name__, str(exc)[:100])})  # noqa: UP031
        if progress is not None:
            try:  # noqa: SIM105
                progress({"index": index, "total": len(payloads),
                          "ok": ok, "fail": fail,
                          "title": title})
            except Exception:  # noqa: BLE001
                pass
    return {"ok": ok, "fail": fail, "results": results}
