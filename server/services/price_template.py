from __future__ import annotations
from collections.abc import Mapping
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
FALLBACK_EXCHANGE_RATE = Decimal("1.6393")
DEFAULT_FREIGHT_TABLE = {
    "currency": "MYR",
    "firstWeightGrams": 30,
    "firstWeightPrice": 0.06,
    "continuedUnitGrams": 10,
    "continuedUnitPrice": 0.08,
}
OFFICIAL_FREIGHT_TABLES: dict[str, dict[str, Any]] = {
    "MY": {"currency": "MYR", "firstWeightGrams": 30,
           "firstWeightPrice": 0.06, "continuedUnitGrams": 10,
           "continuedUnitPrice": 0.08},
    "PH": {"currency": "PHP", "firstWeightGrams": 10,
           "firstWeightPrice": 5.00, "continuedUnitGrams": 10,
           "continuedUnitPrice": 4.50},
    "TH": {"currency": "THB", "firstWeightGrams": 10,
           "firstWeightPrice": 0.40, "continuedUnitGrams": 10,
           "continuedUnitPrice": 0.40},
    "VN": {"currency": "VND", "firstWeightGrams": 10,
           "firstWeightPrice": 500, "continuedUnitGrams": 10,
           "continuedUnitPrice": 500},
    "SG": {"currency": "SGD", "firstWeightGrams": 40,
           "firstWeightPrice": 0.98, "continuedUnitGrams": 10,
           "continuedUnitPrice": 0.15},
}
def official_freight_table(site: Any) -> dict[str, Any]:
    key = str(site or "MY").strip().upper()
    table = OFFICIAL_FREIGHT_TABLES.get(key) or OFFICIAL_FREIGHT_TABLES["MY"]
    return dict(table)
DEFAULT_TEMPLATE: dict[str, Any] = {
    "name": "马来",
    "site": "MY",
    "currency": "CNY",
    "profitType": "bySalePriceProfit",
    "profitPercent": 20.0,
    "discount": None,
    "freightMode": "officialCrossBorder",
    "lastMileFreightCny": 16.63,
    "weightSource": "spu",
    "platformCommissionPercent": None,
    "paymentChargePercent": 3.78,
    "vatChargePercent": 10.0,
    "withdrawChargePercent": 1.0,
    "sfpChargePercent": None,
    "affiliateChargePercent": None,
    "bcpChargePercent": 3.24,
    "platformSupportCny": 0.83,
    "lastMileFreightServiceTaxPercent": None,
    "otherChargeCny": None,
    "activityChargePercent": 0.0,
    "tariffChargePercent": 0.0,
    "freeShippingChargePercent": 0.0,
    "eCommerceGrowthChargePercent": 0.0,
    "consumptionTaxChargePercent": 0.0,
    "localConsumptionTaxChargePercent": 0.0,
    "orderProcessCny": None,
    "enterpriseWithholdPercent": 0.0,
    "freightTable": dict(DEFAULT_FREIGHT_TABLE),
}
FIXED_CNY_FIELDS = (
    "lastMileFreightCny",
    "platformSupportCny",
    "otherChargeCny",
    "orderProcessCny",
)
EXTRA_CHARGE_FIELDS = (
    "activityChargePercent",
    "tariffChargePercent",
    "freeShippingChargePercent",
    "eCommerceGrowthChargePercent",
    "consumptionTaxChargePercent",
    "localConsumptionTaxChargePercent",
)
SITE_CHARGE_FIELDS: dict[str, tuple[str, ...]] = {
    "_common": (
        "profitPercent",
        "discount",
        "freightMode",
        "lastMileFreightCny",
        "platformCommissionPercent",
        "paymentChargePercent",
        "withdrawChargePercent",
        "otherChargeCny",
    ),
    "MY": (
        "vatChargePercent",
        "sfpChargePercent",
        "affiliateChargePercent",
        "bcpChargePercent",
        "platformSupportCny",
        "lastMileFreightServiceTaxPercent",
    ),
    "TH": (
        "vatChargePercent",
        "tariffChargePercent",
        "affiliateChargePercent",
        "orderProcessCny",
        "eCommerceGrowthChargePercent",
    ),
    "VN": (
        "vatChargePercent",
        "sfpChargePercent",
        "affiliateChargePercent",
        "orderProcessCny",
        "enterpriseWithholdPercent",
    ),
    "PH": (
        "affiliateChargePercent",
        "freeShippingChargePercent",
        "eCommerceGrowthChargePercent",
        "orderProcessCny",
    ),
    "SG": (
        "consumptionTaxChargePercent",
        "affiliateChargePercent",
        "bcpChargePercent",
    ),
}
def site_charge_fields(site: Any) -> list[str]:
    text = str(site or "").strip().upper()
    fields = list(SITE_CHARGE_FIELDS["_common"])
    for extra in SITE_CHARGE_FIELDS.get(text, ()):
        if extra not in fields:
            fields.append(extra)
    return fields
class PriceTemplateError(ValueError):
    pass
def _decimal(value: Any, field: str) -> Decimal:
    if value in (None, ""):
        raise PriceTemplateError(f"{field} 未填写")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PriceTemplateError(f"{field} 不是有效数字") from exc
    if not number.is_finite():
        raise PriceTemplateError(f"{field} 不是有效数字")
    return number
def _optional_decimal(value: Any, field: str) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, bool):
        raise PriceTemplateError(f"{field} 不是有效数字")
    return _decimal(value, field)
def _percent(value: Any, field: str) -> Decimal:
    number = _optional_decimal(value, field)
    if number < 0 or number >= 100:
        raise PriceTemplateError(f"{field} 必须在 0 到 100 之间")
    return number
def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
def _site_base_template(site: Any) -> dict[str, Any]:
    base = dict(DEFAULT_TEMPLATE)
    key = str(site or "").strip().upper()
    if not key:
        return base
    allowed = set(SITE_CHARGE_FIELDS.get(key, ())) | set(SITE_CHARGE_FIELDS["_common"])
    money_or_rate = (
        "platformCommissionPercent", "paymentChargePercent", "vatChargePercent",
        "withdrawChargePercent", "sfpChargePercent", "affiliateChargePercent",
        "bcpChargePercent", "lastMileFreightServiceTaxPercent",
        "enterpriseWithholdPercent", "platformSupportCny", "orderProcessCny",
        "otherChargeCny",
        *EXTRA_CHARGE_FIELDS,
    )
    for field in money_or_rate:
        if field not in allowed:
            base[field] = None
    return base
def normalize_template(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    site_hint = ""
    if isinstance(raw, Mapping):
        site_hint = str(raw.get("site") or "").strip().upper()
    template = _site_base_template(site_hint)
    explicit_table: Mapping[str, Any] | None = None
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if key == "freightTable" and isinstance(value, Mapping):
                explicit_table = value
            elif key in DEFAULT_TEMPLATE:
                template[key] = value
    name = str(template.get("name") or "马来").strip()
    if not name or len(name) > 64:
        raise PriceTemplateError("模板名称必须是 1 到 64 个字符")
    template["name"] = name
    site = str(template.get("site") or "MY").strip().upper()
    if not site.isalnum() or len(site) > 8:
        raise PriceTemplateError("站点代码无效")
    template["site"] = site
    if template.get("profitType") not in {"bySalePriceProfit", "byCostProfit"}:
        raise PriceTemplateError("利润方式无效")
    template["profitPercent"] = float(_percent(template.get("profitPercent"), "利润率"))
    for field in ("paymentChargePercent", "vatChargePercent", "withdrawChargePercent",
                  "bcpChargePercent"):
        template[field] = float(_percent(template.get(field), field))
    for field in ("platformCommissionPercent", "sfpChargePercent",
                  "affiliateChargePercent", "lastMileFreightServiceTaxPercent",
                  "enterpriseWithholdPercent"):
        template[field] = float(_percent(template.get(field), field))
    for field in EXTRA_CHARGE_FIELDS:
        template[field] = float(_percent(template.get(field), field))
    template["lastMileFreightCny"] = float(
        _optional_decimal(template.get("lastMileFreightCny"), "尾程运费"))
    template["platformSupportCny"] = float(
        _optional_decimal(template.get("platformSupportCny"), "平台支持费"))
    template["otherChargeCny"] = float(
        _optional_decimal(template.get("otherChargeCny"), "其他费用"))
    template["orderProcessCny"] = float(
        _optional_decimal(template.get("orderProcessCny"), "订单处理服务费"))
    if explicit_table is not None:
        table = dict(official_freight_table(site))
        table.update(explicit_table)
    else:
        table = official_freight_table(site)
    template["freightTable"] = dict(table)
    first_g = _decimal(table.get("firstWeightGrams"), "起重重量")
    first_price = _optional_decimal(table.get("firstWeightPrice"), "起重价格")
    unit_g = _decimal(table.get("continuedUnitGrams"), "续重单位")
    unit_price = _optional_decimal(table.get("continuedUnitPrice"), "续重价格")
    if first_g <= 0 or unit_g <= 0:
        raise PriceTemplateError("运价表的重量必须大于 0")
    if first_price < 0 or unit_price < 0:
        raise PriceTemplateError("运价表的价格不能为负")
    template["freightTable"] = {
        "currency": str(table.get("currency") or "MYR"),
        "firstWeightGrams": float(first_g),
        "firstWeightPrice": float(first_price),
        "continuedUnitGrams": float(unit_g),
        "continuedUnitPrice": float(unit_price),
    }
    variable = (template["paymentChargePercent"] + template["vatChargePercent"]
                + template["withdrawChargePercent"] + template["bcpChargePercent"]
                + template["platformCommissionPercent"]
                + template["sfpChargePercent"] + template["affiliateChargePercent"]
                + template["lastMileFreightServiceTaxPercent"]
                + template["enterpriseWithholdPercent"]
                + sum(template[field] for field in EXTRA_CHARGE_FIELDS))
    if template["profitType"] == "bySalePriceProfit":
        vat = Decimal(str(template["vatChargePercent"]))
        vat_share = vat / (Decimal("100") + vat) * Decimal("100")
        effective = (Decimal(str(template["profitPercent"])) + vat_share
                     + Decimal(str(variable - template["vatChargePercent"])))
        if effective >= Decimal("100"):
            raise PriceTemplateError("利润率与各项费率合计不允许计算售价")
    return template
def cross_border_freight_myr(weight_kg: Any, template: Mapping[str, Any]) -> Decimal:
    grams = _decimal(weight_kg, "包裹重量") * Decimal("1000")
    table = template.get("freightTable") or DEFAULT_FREIGHT_TABLE
    first_g = Decimal(str(table.get("firstWeightGrams", DEFAULT_FREIGHT_TABLE["firstWeightGrams"])))
    first_price = Decimal(str(
        table.get("firstWeightPrice", DEFAULT_FREIGHT_TABLE["firstWeightPrice"])))
    unit_g = Decimal(str(
        table.get("continuedUnitGrams", DEFAULT_FREIGHT_TABLE["continuedUnitGrams"])))
    unit_price = Decimal(str(
        table.get("continuedUnitPrice", DEFAULT_FREIGHT_TABLE["continuedUnitPrice"])))
    if grams <= first_g:
        return _money(first_price)
    extra = grams - first_g
    units = (extra / unit_g).to_integral_value(rounding=ROUND_HALF_UP)
    return _money(first_price + units * unit_price)
def resolve_rate_with_source(product: Mapping[str, Any] | None,
                             override: Any = None,
                             *, allow_live: bool = True,
                             site: Any = None,
                             template: Mapping[str, Any] | None = None,
                             ) -> tuple[Decimal, str]:
    from services import exchange_rate
    currency = _resolve_currency(site=site, template=template)
    if override not in (None, ""):
        rate = _decimal(override, "汇率")
        if rate <= 0:
            raise PriceTemplateError("汇率必须大于 0")
        return rate, "手动填写"
    if allow_live:
        cached, source = exchange_rate.cached_rate(currency=currency)
        if cached is not None:
            return cached, f"缓存汇率（{source}）· {currency}"
        live, source = exchange_rate.live_rate(currency=currency)
        if live is not None:
            return live, f"实时汇率（{source}）· {currency}"
        fallback = exchange_rate.fallback_rate(currency)
        return fallback, f"内置汇率（网络不可用，{fallback} · {currency}）"
    fallback = exchange_rate.fallback_rate(currency)
    return fallback, f"内置汇率（{fallback} · {currency}）"
def _resolve_currency(*, site: Any = None,
                      template: Mapping[str, Any] | None = None) -> str:
    from services import exchange_rate
    declared = ""
    if isinstance(template, Mapping):
        declared = str((template.get("freightTable") or {}).get("currency") or "").strip().upper()
    explicit_site = str(site or "").strip().upper()
    if explicit_site:
        return exchange_rate.currency_for_site(explicit_site)
    if declared:
        return declared
    if isinstance(template, Mapping):
        inner = str(template.get("site") or "").strip().upper()
        if inner:
            return exchange_rate.currency_for_site(inner)
    return exchange_rate.currency_for_site(None)
def resolve_rate(product: Mapping[str, Any] | None, override: Any = None,
                 *, site: Any = None,
                 template: Mapping[str, Any] | None = None) -> Decimal:
    return resolve_rate_with_source(product, override, site=site,
                                    template=template)[0]
RATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("vatChargePercent", "VAT"),
    ("paymentChargePercent", "支付手续费"),
    ("platformCommissionPercent", "平台佣金"),
    ("bcpChargePercent", "BCP"),
    ("withdrawChargePercent", "提现费"),
    ("sfpChargePercent", "SFP"),
    ("affiliateChargePercent", "达人佣金"),
    ("lastMileFreightServiceTaxPercent", "尾程服务税"),
    ("activityChargePercent", "活动费"),
    ("tariffChargePercent", "关税"),
    ("freeShippingChargePercent", "包邮成本"),
    ("eCommerceGrowthChargePercent", "电商增长费"),
    ("consumptionTaxChargePercent", "消费税"),
    ("localConsumptionTaxChargePercent", "地方消费税"),
)
def _declared(template: Mapping[str, Any] | None) -> dict[str, Any]:
    declared = dict(DEFAULT_TEMPLATE)
    if isinstance(template, Mapping):
        for key, value in template.items():
            if key in DEFAULT_TEMPLATE:
                declared[key] = value
    return declared
def display_price(purchase_cny: Any, weight_kg: Any, template: Mapping[str, Any], *,
                  rate: Any) -> dict[str, Any]:
    rate_d = _decimal(rate, "汇率")
    if rate_d <= 0:
        raise PriceTemplateError("汇率必须大于 0")
    purchase = _decimal(purchase_cny, "产品采购价")
    if purchase <= 0:
        raise PriceTemplateError("产品采购价必须大于 0")
    weight = _decimal(weight_kg, "产品包裹重量")
    if weight <= 0:
        raise PriceTemplateError("产品包裹重量必须大于 0")
    freight = cross_border_freight_myr(weight, template)
    last_mile_myr = Decimal(str(template.get("lastMileFreightCny") or 0)) / rate_d
    support_myr = _money(Decimal(str(template.get("platformSupportCny") or 0)) / rate_d)
    other_myr = _money(Decimal(str(template.get("otherChargeCny") or 0)) / rate_d)
    order_process_myr = _money(
        Decimal(str(template.get("orderProcessCny") or 0)) / rate_d)
    purchase_myr = _money(purchase / rate_d)
    from services import exchange_rate as _exchange_rate
    _site = str(template.get("site") or "").strip().upper()
    _declared_currency = str(
        (template.get("freightTable") or {}).get("currency") or "").strip().upper()
    currency = (_exchange_rate.currency_for_site(_site) if _site
                else (_declared_currency or _exchange_rate.DEFAULT_CURRENCY))
    declared = _declared(template)
    missing_rate_fields = [name for name, _label in RATE_FIELDS
                           if declared.get(name) in (None, "")]
    vat_pct = Decimal(str(template.get("vatChargePercent") or 0))
    payment_pct = Decimal(str(template.get("paymentChargePercent") or 0))
    commission_pct = Decimal(str(template.get("platformCommissionPercent") or 0))
    bcp_pct = Decimal(str(template.get("bcpChargePercent") or 0))
    withdraw_pct = Decimal(str(template.get("withdrawChargePercent") or 0))
    sfp_pct = Decimal(str(template.get("sfpChargePercent") or 0))
    affiliate_pct = Decimal(str(template.get("affiliateChargePercent") or 0))
    last_mile_tax_pct = Decimal(str(template.get("lastMileFreightServiceTaxPercent") or 0))
    extra_pct = {field: Decimal(str(template.get(field) or 0))
                 for field in EXTRA_CHARGE_FIELDS}
    withhold_pct = Decimal(str(template.get("enterpriseWithholdPercent") or 0))
    profit_pct = Decimal(str(template.get("profitPercent") or 0))
    profit_by_sale = template.get("profitType", "bySalePriceProfit") == "bySalePriceProfit"
    def parts(price: Decimal) -> dict[str, Decimal]:
        vat = price * vat_pct / (Decimal("100") + vat_pct) if vat_pct else Decimal("0")
        service_tax = (last_mile_myr * last_mile_tax_pct / Decimal("100")
                       if last_mile_tax_pct else Decimal("0"))
        payment = payment_pct / Decimal("100") * (price + last_mile_myr + service_tax)
        commission = commission_pct / Decimal("100") * price
        bcp = bcp_pct / Decimal("100") * price
        sfp = sfp_pct / Decimal("100") * price
        affiliate = affiliate_pct / Decimal("100") * price
        pretax = price - vat - freight
        tariff_rate = extra_pct.get("tariffChargePercent") or Decimal("0")
        tariff_base = price - vat
        tariff = (tariff_base * tariff_rate / (Decimal("100") + tariff_rate)
                  if tariff_rate else Decimal("0"))
        withhold = withhold_pct / Decimal("100") * price if withhold_pct else Decimal("0")
        extra_on_price = sum(
            (extra_pct.get(field) or Decimal("0")) / Decimal("100") * price
            for field in EXTRA_CHARGE_FIELDS
            if field != "tariffChargePercent")
        withdraw = withdraw_pct / Decimal("100") * (
            pretax - payment - bcp - support_myr - commission - sfp - affiliate
            - tariff - withhold - order_process_myr - extra_on_price)
        profit = (profit_pct / Decimal("100") * price if profit_by_sale
                  else profit_pct / Decimal("100") * (purchase_myr + freight))
        lines = {
            "purchasePrice": purchase_myr,
            "merchantFreight": freight,
            "vat": vat,
            "paymentCharge": payment,
            "platformCommission": commission,
            "withdrawCharge": withdraw,
            "bcpCharge": bcp,
            "sfpCharge": sfp,
            "affiliateCharge": affiliate,
            "lastMileTax": service_tax,
            "platformSupport": support_myr,
            "otherCharge": other_myr,
            "orderProcess": order_process_myr,
            "enterpriseWithhold": withhold,
            "profit": profit,
            "pretaxPrice": pretax,
        }
        for field, pct in extra_pct.items():
            if not pct:
                lines[field] = Decimal("0")
                continue
            if field in ("consumptionTaxChargePercent",
                         "localConsumptionTaxChargePercent"):
                lines[field] = price * pct / (Decimal("100") + pct)
            else:
                lines[field] = price * pct / Decimal("100")
        if tariff_rate:
            lines["tariffChargePercent"] = tariff
        return lines
    cost_keys = ("purchasePrice", "merchantFreight", "vat", "paymentCharge",
                 "platformCommission", "withdrawCharge", "bcpCharge", "sfpCharge",
                 "affiliateCharge", "lastMileTax", "platformSupport", "otherCharge",
                 "orderProcess", "enterpriseWithhold",
                 *EXTRA_CHARGE_FIELDS)
    def residual(price: Decimal) -> Decimal:
        lines = parts(price)
        return sum(lines[k] for k in cost_keys) + lines["profit"] - price
    lo, hi = Decimal("0.01"), Decimal("1000000")
    if residual(lo) < 0 or residual(hi) > 0:
        raise PriceTemplateError("无法解出售价：利润率与费率组合不可行")
    for _ in range(200):
        mid = (lo + hi) / 2
        if residual(mid) > 0:
            lo = mid
        else:
            hi = mid
    price = _money((lo + hi) / 2)
    lines = parts(price)
    return {
        "price": float(price),
        "currency": currency,
        "rate": float(rate_d),
        "purchasePriceCny": float(purchase),
        "packageWeightKg": float(weight),
        "templateName": template.get("name"),
        "lines": {key: float(value) for key, value in lines.items()},
        "linesCny": {key: float(value * rate_d) for key, value in lines.items()},
        "missingRateFields": missing_rate_fields,
        "isEstimate": bool(missing_rate_fields),
        "freightAssumption": (
            "按模板运费表计算"
            if template.get("freightTable") or template.get("firstWeightGrams")
            else "模板没有运费表，按 0 计运费"),
    }
def preview_price(purchase_cny: Any, weight_kg: Any, template: Mapping[str, Any], *,
                  rate: Any = None) -> dict[str, Any]:
    normalized = normalize_template(template)
    template_site = str(template.get("site") or "").strip().upper() or None
    if rate in (None, ""):
        rate_d, rate_source = resolve_rate_with_source(
            None, None, site=template_site, template=template)
    else:
        rate_d, rate_source = resolve_rate_with_source(
            None, rate, site=template_site, template=template)
    result = display_price(purchase_cny, weight_kg, normalized, rate=rate_d)
    declared = _declared(template)
    result["missingRateFields"] = [name for name, _label in RATE_FIELDS
                                   if declared.get(name) in (None, "")]
    result["isEstimate"] = bool(result["missingRateFields"])
    result["rateSource"] = rate_source
    return result
def apply_template(item: Mapping[str, Any], template: Mapping[str, Any], *,
                   rate: Any = None, purchase_price: Any = None
                   ) -> tuple[dict[str, Any], dict[str, Any]]:
    result = deepcopy(dict(item))
    weight = result.get("weight")
    if weight in (None, ""):
        raise PriceTemplateError("商品重量为空，不能套用定价模板")
    sku_map = result.get("skuMap")
    if not isinstance(sku_map, dict) or not sku_map:
        raise PriceTemplateError("商品没有 SKU，不能套用定价模板")
    rate_d, rate_source = resolve_rate_with_source(result, rate, template=template)
    by_spu = template.get("weightSource", "spu") != "sku"
    samples: list[dict[str, Any]] = []
    changed = 0
    for key, sku in sku_map.items():
        if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
            continue
        purchase = purchase_price if purchase_price not in (None, "") else sku.get("originPrice")
        if purchase in (None, ""):
            raise PriceTemplateError(f"SKU {key} 采购价缺失，请补充采购价后再套用定价模板")
        sku_weight = weight if by_spu else (sku.get("weight") or weight)
        calculation = display_price(purchase, sku_weight, template, rate=rate_d)
        new_price = Decimal(str(calculation["price"]))
        old_price = sku.get("price")
        try:
            old_d = _decimal(old_price, f"SKU {key}.price")
        except PriceTemplateError:
            old_d = None
        new_include = new_price
        old_include = sku.get("priceIncludeVat")
        include_moved = False
        if old_include not in (None, ""):
            try:
                include_moved = _money(_decimal(old_include, "priceIncludeVat")) != new_include
            except PriceTemplateError:
                include_moved = False
        changed += int(old_d is None or _money(old_d) != new_price or include_moved)
        sku["price"] = float(new_price)
        sku["priceIncludeVat"] = float(new_include)
        if len(samples) < 10:
            samples.append({
                "skuKey": str(key),
                "purchaseCny": float(_decimal(purchase, "purchase")),
                "weightKg": float(_decimal(sku_weight, "weight")),
                "before": float(old_d) if old_d is not None else None,
                "after": float(new_price),
                "calculation": calculation,
            })
    if not samples:
        raise PriceTemplateError("没有可套用定价模板的有效 SKU")
    return result, {
        "templateName": template.get("name"),
        "rate": float(rate_d),
        "rateSource": rate_source,
        "changedCount": changed,
        "skuCount": len(samples),
        "samples": samples,
    }
def list_upstream_templates(raw: Any) -> list[dict[str, Any]]:
    data = raw if isinstance(raw, Mapping) else {}
    if isinstance(data.get("data"), Mapping):
        data = data["data"]
    rows = data.get("priceTemplateList")
    if not isinstance(rows, list):
        rows = [data] if data else []
    templates: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        templates.append({
            "name": name.strip(),
            "site": str(row.get("site") or "").strip().upper(),
            "profitType": row.get("profitType"),
            "profitPercent": row.get("profitPercent"),
            "currency": row.get("currency"),
            "weightSource": "spu" if row.get("weightRefType", "spu") == "spu" else "sku",
        })
    return templates
def pick_upstream_template(raw: Any, name: Any = "") -> Mapping[str, Any]:
    data = raw if isinstance(raw, Mapping) else {}
    if isinstance(data.get("data"), Mapping):
        data = data["data"]
    rows = [row for row in (data.get("priceTemplateList") or [])
            if isinstance(row, Mapping) and str(row.get("name") or "").strip()]
    if not rows:
        raise PriceTemplateError("妙手没有返回定价模板，请先连接妙手")
    wanted = str(name or "").strip()
    if not wanted:
        if len(rows) == 1:
            return rows[0]
        names = "、".join(f"「{str(r.get('name')).strip()}」" for r in rows)
        raise PriceTemplateError(f"妙手有 {len(rows)} 套定价模板，请先选择用哪一套：{names}")
    for row in rows:
        if str(row.get("name") or "").strip() == wanted:
            return row
    names = "、".join(f"「{str(r.get('name')).strip()}」" for r in rows)
    raise PriceTemplateError(f"妙手里没有名为「{wanted}」的模板，现有：{names}")
def merge_from_upstream(raw: Any, existing: Mapping[str, Any] | None = None,
                        site_defaults: Mapping[str, Any] | None = None,
                        *, template_name: Any = "") -> dict[str, Any]:
    data = raw if isinstance(raw, Mapping) else {}
    if isinstance(data.get("data"), Mapping):
        data = data["data"]
    source = pick_upstream_template(raw, template_name)
    defaults = site_defaults if isinstance(site_defaults, Mapping) else {}
    if isinstance(defaults.get("data"), Mapping):
        defaults = defaults["data"]
    stored = (normalize_template(existing) if isinstance(existing, Mapping)
              else normalize_template(None))
    name = source.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PriceTemplateError("妙手模板没有名称，无法同步")
    site = str(source.get("site") or stored.get("site") or "MY").strip().upper()
    rate_map = defaults.get("tiktokCbSiteAndDefaultChargePercentMap") or {}
    site_rate = rate_map.get(site) or {}
    support_cny_map = defaults.get("siteAndDefaultPlatformSupportChargeCNYMap") or {}
    def pick(local_key: str, remote_keys: tuple[str, ...], site_field: str = "") -> Any:
        for key in remote_keys:
            if key in source:
                return None if source.get(key) in (None, "") else source.get(key)
        if stored.get(local_key) not in (None, ""):
            return stored.get(local_key)
        if site_field:
            return None if site_rate.get(site_field) in (None, "") else site_rate.get(site_field)
        return None
    support = pick("platformSupportCny", ("platformSupportCharge",))
    if support is None and stored.get("platformSupportCny") in (None, ""):
        support = support_cny_map.get(site)
    synced = {
        "name": name.strip(),
        "site": site,
        "currency": str(source.get("currency") or stored.get("currency") or "CNY"),
        "profitType": source.get("profitType") or stored.get("profitType"),
        "profitPercent": pick("profitPercent", ("profitPercent",)),
        "lastMileFreightCny": pick("lastMileFreightCny", ("buyerLogisticCharge",)),
        "platformCommissionPercent": pick("platformCommissionPercent", ("platformChargePercent",)),
        "paymentChargePercent": pick("paymentChargePercent", ("paymentChargePercent",),
                                     "paymentChargePercent"),
        "vatChargePercent": pick("vatChargePercent", ("vatChargePercent",), "vatChargePercent"),
        "withdrawChargePercent": pick("withdrawChargePercent", ("withdrawChargePercent",),
                                      "withdrawChargePercent"),
        "bcpChargePercent": pick("bcpChargePercent", ("bcpChargePercent",), "bcpChargePercent"),
        "sfpChargePercent": pick("sfpChargePercent", ("sfpChargePercent",), "sfpChargePercent"),
        "affiliateChargePercent": pick("affiliateChargePercent", ("affiliateChargePercent",),
                                       "affiliateChargePercent"),
        "platformSupportCny": support,
        "lastMileFreightServiceTaxPercent": pick(
            "lastMileFreightServiceTaxPercent", ("lastMileFreightServiceTaxPercent",)),
        "otherChargeCny": pick("otherChargeCny", ("otherCharge",)),
        "weightSource": ("spu" if source.get("weightRefType", "spu") == "spu" else "sku")
                        if "weightRefType" in source else stored.get("weightSource"),
        "freightTable": dict(stored.get("freightTable") or DEFAULT_FREIGHT_TABLE),
    }
    for field in EXTRA_CHARGE_FIELDS:
        synced[field] = pick(field, (field,), field)
    return normalize_template(synced)
