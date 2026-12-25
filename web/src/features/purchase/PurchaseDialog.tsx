// features/purchase/PurchaseDialog —— 采购（1688）弹窗（2026-12-23）
//
// 照着妙手「合并采购(1688)」那一屏做的：
//   采购账号（当前绑定的 1688 账号）· 选择货代 · 货代收货地址 · 货代备注
//   下面左「平台产品」（订单商品）右「1688 采购产品」（货源链接 → 查规格 → 选规格）
//   下单方式：批发价 / 代发价（妙手接口 flow：general-批发 / fenxiao-代发）
//   给商家留言
//
// 数据来源（全部走妙手 MCP）：
//   GET  /purchase/options     货源账号 + 仓库 + 供应商
//   GET  /purchase/forwarders  货代（三方仓授权 + 货代仓库地址）
//   GET  /purchase/addresses   货源账号的收货地址（没选货代时用）
//   POST /purchase/source-skus 1688 链接 → 1688 商品 SKU 列表
//   POST /purchase/orders/create 建 1688 采购单（save 草稿 / create1688Order 下单）
//
// 货代下单实测（2026-12-23）：warehouseId 要用货代仓库 ID（987），
// warehouseType=forwarder，thirdWarehouseProviderAuthId=1236973；
// 用 5252379 / 1732655 都报 responseParseError 且查不到采购单。
// 货代仓库接口不返回省/市，但 consigneeInfo.province 必填，所以这里给两个输入框。

import { useCallback, useEffect, useMemo, useState } from "react";
import { Search } from "lucide-react";
import { Badge, Button, Dialog, DropdownSelect, Input, toast } from "@/components/ui";
import { api, apiErrorMessage } from "@/lib/api";

interface ResellerAccount {
  resellerAccountId?: string;
  resellerAccount?: string;
  platform?: string;
}

interface Warehouse {
  warehouseId?: number | string;
  warehouseName?: string;
  isDefault?: number;
}

interface Supplier {
  goodsSupplierId?: string;
  shopName?: string;
}

interface Address {
  province?: string;
  city?: string;
  county?: string;
  town?: string;
  fullname?: string;
  mobile?: string;
  address?: string;
}

interface ForwarderWarehouse {
  authWarehouseId?: string;
  warehouseId?: string;
  warehouseName?: string;
  address?: string;
  contactName?: string;
  contactPhone?: string;
}

interface Forwarder {
  authId?: string;
  providerName?: string;
  providerId?: string;
  appCustomerId?: string;
  warehouses?: ForwarderWarehouse[];
}

interface SourceSku {
  sourceItemId?: string;
  sourceSkuId?: string;
  sourceSpecId?: string;
  sourceImgUrl?: string;
  sourceSkuSubName?: string;
  sourcePrice?: string | null;
  sourceTitle?: string;
  sourceProductUrl?: string;
}

export interface PurchaseItemRow {
  title?: string;
  skuSubName?: string;
  quantity?: number;
  picUrl?: string;
  platformSkuId?: string;
  platformItemId?: string;
  platformOuterSkuId?: string;
  discountedPrice?: number;
  originalPrice?: number;
}

interface ItemState {
  sourceUrl: string;
  skus: SourceSku[];
  skuIndex: number;
  loading: boolean;
  error: string;
}

const EMPTY_ITEM: ItemState = { sourceUrl: "", skus: [], skuIndex: 0, loading: false, error: "" };

/** 1688 的 SKU 名是「颜色 尺码」（"KK-1白蓝 39" / "黄色 35"），按最后一个空格拆。 */
function splitSpec(name?: string): { color: string; size: string } {
  const text = (name ?? "").trim();
  const idx = text.lastIndexOf(" ");
  if (idx <= 0) return { color: text, size: "" };
  return { color: text.slice(0, idx).trim(), size: text.slice(idx + 1).trim() };
}

/** 妙手在金额后面标对应人民币：VND73306(¥18.89)。 */
function moneyWithCny(value: unknown, currency: unknown, rate: unknown): string {
  if (value === null || value === undefined) return "—";
  const num = Number(value);
  const r = Number(rate);
  const base = `${currency ?? ""}${num}`.trim();
  if (Number.isFinite(num) && Number.isFinite(r) && r > 0) {
    return `${base}(¥${(num / r).toFixed(2)})`;
  }
  return base;
}

/** 卖家 SKU 前缀就是 1688 offer id（实测 926479477034 / 768297958894 都能查到 1688 商品）。
 *  妙手界面上的 1688 货源来自它自己的货源库，MCP 没开这个查询，只能从这捡。 */
function offerUrlFromOuterSku(outer?: string): string {
  const match = /^(\d{9,15})/.exec((outer ?? "").trim());
  return match ? `https://detail.1688.com/offer/${match[1]}.html` : "";
}

export interface PurchaseDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accountId: string | null;
  items: PurchaseItemRow[];
  orderSn?: string;
  currency?: string;
  exchangeRate?: number;
  onDone: () => void;
}

export function PurchaseDialog({
  open, onOpenChange, accountId, items, orderSn, currency, exchangeRate, onDone,
}: PurchaseDialogProps) {
  const [resellerAccounts, setResellerAccounts] = useState<ResellerAccount[]>([]);
  const [warehouses, setWarehouses] = useState<Warehouse[]>([]);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [forwarders, setForwarders] = useState<Forwarder[]>([]);
  const [addresses, setAddresses] = useState<Address[]>([]);
  const [resellerAccountId, setResellerAccountId] = useState<string | null>(null);
  const [forwarderId, setForwarderId] = useState<string | null>(null);
  const [forwarderWarehouseIndex, setForwarderWarehouseIndex] = useState(0);
  const [addressIndex, setAddressIndex] = useState(0);
  // 货代仓库接口不返回省/市，但 consigneeInfo.province 必填（实测空串报「province 必填」）。
  // 奥皇云仓在东莞，固定用这两个值，界面上不再让用户填（负责人 2026-12-23 要求去掉）。
  const province = "广东省";
  const city = "东莞市";
  const [warehouseId, setWarehouseId] = useState<string | null>(null);
  const [supplierId, setSupplierId] = useState<string | null>(null);
  const [itemStates, setItemStates] = useState<ItemState[]>([]);
  const [busy, setBusy] = useState<"" | "save" | "order">("");
  const [specTarget, setSpecTarget] = useState<{ index: number; color: string; size: string; qty: number } | null>(null);
  const [qtyMap, setQtyMap] = useState<Record<number, number>>({});
  const [loadingOptions, setLoadingOptions] = useState(false);

  useEffect(() => {
    if (!open || !accountId) return;
    setLoadingOptions(true);
    void api
      .get<{
        resellerAccounts: ResellerAccount[];
        warehouses: Warehouse[];
        suppliers: Supplier[];
      }>("/purchase/options", { query: { accountId }, timeoutMs: 120_000 })
      .then((result) => {
        const accounts = result.resellerAccounts ?? [];
        setResellerAccounts(accounts);
        setWarehouses(result.warehouses ?? []);
        setSuppliers(result.suppliers ?? []);
        setResellerAccountId((prev) => prev ?? accounts[0]?.resellerAccountId ?? null);
        const defaultWarehouse = (result.warehouses ?? []).find((w) => Number(w.isDefault) === 1)
          ?? (result.warehouses ?? [])[0];
        setWarehouseId((prev) => prev ?? (defaultWarehouse?.warehouseId != null
          ? String(defaultWarehouse.warehouseId) : null));
        setSupplierId((prev) => prev ?? (result.suppliers ?? [])[0]?.goodsSupplierId ?? null);
      })
      .catch((caught) => toast.error("加载采购选项失败", { description: apiErrorMessage(caught) }))
      .finally(() => setLoadingOptions(false));

    void api
      .get<{ forwarders: Forwarder[] }>("/purchase/forwarders", {
        query: { accountId }, timeoutMs: 120_000,
      })
      .then((result) => {
        const list = result.forwarders ?? [];
        setForwarders(list);
        setForwarderId((prev) => prev ?? list[0]?.authId ?? null);
      })
      .catch(() => setForwarders([]));
  }, [open, accountId]);

  useEffect(() => {
    if (!open || !accountId || !resellerAccountId) return;
    void api
      .get<{ addresses: Address[] }>("/purchase/addresses", {
        query: { accountId, resellerAccountId }, timeoutMs: 120_000,
      })
      .then((result) => {
        setAddresses(result.addresses ?? []);
        setAddressIndex(0);
      })
      .catch(() => setAddresses([]));
  }, [open, accountId, resellerAccountId]);

  useEffect(() => {
    if (!open || !accountId) return;
    setItemStates(items.map(() => ({ ...EMPTY_ITEM })));
    setQtyMap({});
    void (async () => {
      // 1) 本地记住的链接（采购过一次就有）
      let links: Record<string, { sourceUrl?: string; sourceSkuId?: string }> = {};
      try {
        const result = await api.get<{ links: Record<string, { sourceUrl?: string; sourceSkuId?: string }> }>(
          "/purchase/links", { query: { accountId }, timeoutMs: 60_000 },
        );
        links = result.links ?? {};
      } catch { /* 读不到就往下走 */ }

      const resolveUrl = (item: PurchaseItemRow): string => {
        const saved = item.platformItemId ? links[item.platformItemId] : undefined;
        return saved?.sourceUrl || offerUrlFromOuterSku(item.platformOuterSkuId);
      };

      // 2) 还没有链接的，走妙手开放平台发布记录反查（platformItemId → sourceItemUrl）
      const missing = items.filter((item) => !resolveUrl(item) && item.platformItemId);
      if (missing.length > 0) {
        try {
          const result = await api.post<{ links: Record<string, string> }>(
            "/purchase/source-links",
            { accountId, platformItemIds: missing.map((item) => item.platformItemId) },
            { timeoutMs: 120_000 },
          );
          for (const [pid, url] of Object.entries(result.links ?? {})) {
            links[pid] = { ...(links[pid] ?? {}), sourceUrl: url };
          }
        } catch { /* 反查失败就手填 */ }
      }

      setItemStates(items.map((item) => ({ ...EMPTY_ITEM, sourceUrl: resolveUrl(item) })));
      items.forEach((item, index) => {
        const url = resolveUrl(item);
        const saved = item.platformItemId ? links[item.platformItemId] : undefined;
        if (url) void lookupSkus(index, url, saved?.sourceSkuId);
      });
    })();
  }, [open, accountId, items]);

  const forwarder = useMemo(
    () => forwarders.find((item) => item.authId === forwarderId) ?? null,
    [forwarders, forwarderId],
  );
  const forwarderWarehouses = forwarder?.warehouses ?? [];
  const forwarderWarehouse = forwarderWarehouses[forwarderWarehouseIndex] ?? null;

  const addressOptions = useMemo(() => addresses.map((item, index) => ({
    value: String(index),
    label: `${item.fullname ?? ""} ${item.mobile ?? ""}`.trim() || `地址 ${index + 1}`,
    description: `${item.province ?? ""}${item.city ?? ""}${item.county ?? ""}${item.address ?? ""}`,
  })), [addresses]);

  const forwarderAddressOptions = useMemo(() => forwarderWarehouses.map((item, index) => ({
    value: String(index),
    label: `${item.contactName ?? ""} ${item.contactPhone ?? ""}`.trim() || `货代仓 ${index + 1}`,
    description: item.address ?? "",
  })), [forwarderWarehouses]);

  const setItem = useCallback((index: number, patch: Partial<ItemState>) => {
    setItemStates((prev) => prev.map((item, i) => (i === index ? { ...item, ...patch } : item)));
  }, []);

  const lookupSkus = async (index: number, urlOverride?: string, preferSkuId?: string): Promise<void> => {
    const state = itemStates[index];
    const url = (urlOverride ?? state?.sourceUrl ?? "").trim();
    if (!url) {
      toast.info("先填 1688 商品链接");
      return;
    }
    setItem(index, { loading: true, error: "" });
    try {
      const result = await api.post<{ skus: SourceSku[] }>("/purchase/source-skus", {
        accountId,
        sourceUrl: url,
      }, { timeoutMs: 120_000 });
      const skus = result.skus ?? [];
      let skuIndex = 0;
      if (preferSkuId) {
        const found = skus.findIndex((item) => String(item.sourceSkuId ?? "") === preferSkuId);
        if (found >= 0) skuIndex = found;
      }
      setItem(index, { skus, skuIndex, loading: false, error: skus.length === 0 ? "这个链接没查到规格" : "" });
    } catch (caught) {
      setItem(index, { loading: false, error: apiErrorMessage(caught) });
    }
  };

  const submit = async (): Promise<void> => {
    if (!accountId) return;
    if (!resellerAccountId) { toast.error("先选采购账号"); return; }
    if (!supplierId) { toast.error("先选供应商（妙手「采购 → 供应商」里要有）"); return; }

    const picked = itemStates
      .map((state, index) => ({ state, index }))
      .filter(({ state }) => state.skus.length > 0);
    if (picked.length === 0) { toast.error("至少给一个商品选好 1688 规格"); return; }

    let consigneeInfo: Record<string, string>;
    let warehouseType = "self";
    let thirdWarehouseProviderAuthId = "";
    let resolvedWarehouseId = warehouseId ?? "";
    if (forwarderWarehouse) {
      if (!province.trim() || !city.trim()) { toast.error("货代地址要填省和市"); return; }
      warehouseType = "forwarder";
      thirdWarehouseProviderAuthId = forwarder?.authId ?? "";
      resolvedWarehouseId = forwarderWarehouse.warehouseId ?? "";
      consigneeInfo = {
        province: province.trim(),
        city: city.trim(),
        fullname: forwarderWarehouse.contactName ?? "",
        mobile: forwarderWarehouse.contactPhone ?? "",
        address: forwarderWarehouse.address ?? "",
      };
    } else {
      const address = addresses[addressIndex];
      if (!address) { toast.error("先选收货地址"); return; }
      if (!resolvedWarehouseId) { toast.error("先选仓库"); return; }
      consigneeInfo = {
        province: address.province ?? "",
        city: address.city ?? "",
        county: address.county ?? "",
        town: address.town ?? "",
        fullname: address.fullname ?? "",
        mobile: address.mobile ?? "",
        address: address.address ?? "",
      };
    }

    if (!window.confirm("提交后会真的向 1688 下单并产生采购金额，确认继续？")) {
      return;
    }

    setBusy("order");
    try {
      const payload = {
        accountId,
        resellerAccountId,
        supplierId,
        warehouseId: resolvedWarehouseId,
        warehouseType,
        thirdWarehouseProviderAuthId,
        goodsShareFeeType: "1",
        flow: "general",
        buyerRemark: "",
        consigneeInfo,
        saveOption: "create1688Order",
        items: picked.map(({ state, index }) => {
          const sku = state.skus[state.skuIndex] ?? state.skus[0];
          return {
            sourceItemId: sku.sourceItemId ?? "",
            sourceSkuId: sku.sourceSkuId ?? "",
            sourceSpecId: sku.sourceSpecId ?? "",
            sourceImgUrl: sku.sourceImgUrl ?? "",
            sourceSkuSubName: sku.sourceSkuSubName ?? "",
            sourcePrice: sku.sourcePrice ?? "",
            sourceTitle: sku.sourceTitle ?? "",
            sourceProductUrl: sku.sourceProductUrl ?? state.sourceUrl.trim(),
            purchaseNum: qtyMap[index] ?? Number(items[index]?.quantity ?? 1),
            purchasePrice: sku.sourcePrice ?? "0",
            platformItemId: items[index]?.platformItemId ?? "",
          };
        }),
      };
      const result = await api.post<{
        created?: { goodsPurchaseOrderId?: number; status?: string };
        record?: { purchaseOrderSn?: string; purchaseOrderPayment?: string };
      }>("/purchase/orders/create", payload, { timeoutMs: 180_000 });
      const created = result.created;
      const record = result.record;
      if (created?.goodsPurchaseOrderId) {
        toast.success(
          record?.purchaseOrderSn
            ? `采购单已下单：${record.purchaseOrderSn}`
            : `采购单已建：${created.goodsPurchaseOrderId}`,
          {
            description: record?.purchaseOrderSn
              ? `采购金额：${record.purchaseOrderPayment ?? "—"}`
              : created.status === "inDraft" ? "状态：草稿" : String(created.status ?? ""),
          },
        );
      } else {
        toast.info("已提交，妙手返回解析失败，请刷新采购单列表确认");
      }
      onDone();
      onOpenChange(false);
    } catch (caught) {
      toast.error("建采购单失败", { description: apiErrorMessage(caught) });
    } finally {
      setBusy("");
    }
  };

  return (
    <>
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={`采购（1688）${orderSn ? ` · ${orderSn}` : ""}`}
      size="xl"
      closeOnOverlay={false}
      footer={(
        <div className="flex items-center justify-end gap-2">
          <Button variant="secondary" onClick={() => onOpenChange(false)}>取消</Button>
          <Button
            variant="primary"
            loading={busy === "order"}
            loadingText="下单中"
            disabled={Boolean(busy)}
            onClick={() => void submit()}
          >
            提交 1688 下单
          </Button>
        </div>
      )}
    >
      <div className="space-y-3">
        <div className="grid grid-cols-2 gap-3">
          <label className="space-y-1 text-xs text-fg-secondary">
            <span>采购账号</span>
            <DropdownSelect
              size="sm"
              className="w-full"
              value={resellerAccountId}
              onChange={(value) => setResellerAccountId(value)}
              options={resellerAccounts.map((item) => ({
                value: String(item.resellerAccountId ?? ""),
                label: `${item.resellerAccount ?? ""} (${item.platform ?? ""})`,
              }))}
              placeholder={loadingOptions ? "加载中…" : "选择采购账号"}
              aria-label="采购账号"
            />
          </label>
          <label className="space-y-1 text-xs text-fg-secondary">
            <span>选择货代</span>
            <DropdownSelect
              size="sm"
              className="w-full"
              value={forwarderId}
              onChange={(value) => { setForwarderId(value); setForwarderWarehouseIndex(0); }}
              options={forwarders.map((item) => ({
                value: String(item.authId ?? ""),
                label: `${item.providerName ?? ""}（商家ID: ${item.appCustomerId ?? ""}）`,
              }))}
              placeholder={forwarders.length === 0 ? "没有货代授权" : "选择货代"}
              aria-label="选择货代"
            />
          </label>
        </div>

        {forwarderWarehouse ? (
          <>
            <label className="block space-y-1 text-xs text-fg-secondary">
              <span>收货地址（货代仓）</span>
              <DropdownSelect
                size="sm"
                className="w-full"
                value={String(forwarderWarehouseIndex)}
                onChange={(value) => setForwarderWarehouseIndex(Number(value))}
                options={forwarderAddressOptions}
                placeholder="选择货代收货地址"
                aria-label="货代收货地址"
              />
            </label>
          </>
        ) : (
          <>
            <label className="block space-y-1 text-xs text-fg-secondary">
              <span>收货地址</span>
              <DropdownSelect
                size="sm"
                className="w-full"
                value={addresses.length > 0 ? String(addressIndex) : null}
                onChange={(value) => setAddressIndex(Number(value))}
                options={addressOptions}
                placeholder={addresses.length === 0 ? "这个采购账号没有地址" : "选择收货地址"}
                aria-label="收货地址"
              />
            </label>
            <div className="grid grid-cols-2 gap-3">
              <label className="space-y-1 text-xs text-fg-secondary">
                <span>仓库</span>
                <DropdownSelect
                  size="sm"
                  className="w-full"
                  value={warehouseId}
                  onChange={(value) => setWarehouseId(value)}
                  options={warehouses.map((item) => ({
                    value: String(item.warehouseId ?? ""),
                    label: item.warehouseName ?? String(item.warehouseId ?? ""),
                  }))}
                  placeholder="选择仓库"
                  aria-label="仓库"
                />
              </label>
              <label className="space-y-1 text-xs text-fg-secondary">
                <span>供应商</span>
                <DropdownSelect
                  size="sm"
                  className="w-full"
                  value={supplierId}
                  onChange={(value) => setSupplierId(value)}
                  options={suppliers.map((item) => ({
                    value: String(item.goodsSupplierId ?? ""),
                    label: item.shopName ?? String(item.goodsSupplierId ?? ""),
                  }))}
                  placeholder={suppliers.length === 0 ? "妙手「采购 → 供应商」里还没有" : "选择供应商"}
                  aria-label="供应商"
                />
              </label>
            </div>
          </>
        )}

        {/* 左：平台产品（订单商品） 右：1688 采购产品（货源链接 → 查规格） */}
        <div className="rounded-md border border-border-subtle">
          <div className="grid grid-cols-2 border-b border-border-subtle bg-canvas-inset/60 px-3 py-1.5 text-xs font-medium text-fg-muted">
            <span>平台产品</span>
            <span>1688 采购产品</span>
          </div>
          {items.map((item, index) => {
            const state = itemStates[index] ?? EMPTY_ITEM;
            const sku = state.skus[state.skuIndex];
            return (
              <div key={index} className="grid grid-cols-2 gap-3 border-b border-border-subtle p-3 last:border-0">
                <div className="flex gap-2">
                  {item.picUrl ? (
                    <img
                      src={item.picUrl}
                      alt=""
                      className="size-14 shrink-0 rounded-md border border-border object-cover"
                      loading="lazy"
                      referrerPolicy="no-referrer"
                    />
                  ) : (
                    <div className="size-14 shrink-0 rounded-md border border-border bg-canvas-inset" />
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-baseline gap-2">
                      <p className="min-w-0 flex-1 truncate text-[13px] leading-5 text-fg" title={item.title ?? ""}>
                        {item.title ?? "—"}
                      </p>
                      <span className="shrink-0 text-[15px] font-bold text-fg">×{Number(item.quantity ?? 0)}</span>
                    </div>
                    <p className="mt-1 text-xs text-fg-muted">产品规格：{item.skuSubName ?? "—"}</p>
                    <p className="text-xs text-fg-muted">平台SKU：{item.platformSkuId ?? "—"}</p>
                    <p className="text-xs text-fg-muted">
                      产品金额：{moneyWithCny(item.discountedPrice ?? item.originalPrice, currency, exchangeRate)}
                    </p>
                  </div>
                </div>

                <div className="flex gap-2">
                  {sku?.sourceImgUrl ? (
                    <img
                      src={sku.sourceImgUrl}
                      alt=""
                      className="size-14 shrink-0 rounded-md border border-border object-cover"
                      loading="lazy"
                      referrerPolicy="no-referrer"
                    />
                  ) : (
                    <div className="size-14 shrink-0 rounded-md border border-border bg-canvas-inset" />
                  )}
                  <div className="min-w-0 flex-1 space-y-1.5">
                    {state.skus.length > 0 && sku ? (
                      <>
                        <p className="truncate text-[13px] text-fg" title={sku.sourceTitle ?? ""}>
                          {sku.sourceTitle ?? "—"}
                        </p>
                        <p className="text-xs text-fg-muted">产品ID：{sku.sourceItemId ?? "—"}</p>
                        <div className="flex items-center gap-2">
                          <button
                            type="button"
                            className="h-7 rounded-sm border border-border px-2 text-xs text-fg hover:bg-surface-hover"
                            onClick={() => {
                              const parts = splitSpec(sku.sourceSkuSubName);
                              setSpecTarget({
                                index,
                                color: parts.color,
                                size: parts.size,
                                qty: Number(item.quantity ?? 1),
                              });
                            }}
                          >
                            {sku.sourceSkuSubName ?? "添加采购规格"}
                          </button>
                          {sku.sourcePrice ? <Badge variant="neutral">¥{sku.sourcePrice}</Badge> : null}
                        </div>
                        <button
                          type="button"
                          className="text-xs text-brand-700 hover:underline"
                          onClick={() => setItem(index, { skus: [], skuIndex: 0, error: "" })}
                        >
                          更换供应商
                        </button>
                      </>
                    ) : (
                      <>
                        <p className="text-xs text-fg-muted">还没有 1688 货源链接</p>
                        <div className="flex items-center gap-2">
                          <Input
                            size="sm"
                            className="flex-1"
                            value={state.sourceUrl}
                            placeholder="粘贴 1688 商品链接"
                            onChange={(event) => setItem(index, { sourceUrl: event.target.value })}
                          />
                          <Button
                            size="sm"
                            variant="secondary"
                            loading={state.loading}
                            loadingText="查询中"
                            onClick={() => void lookupSkus(index)}
                          >
                            <Search className="size-3.5" /> 更换供应商
                          </Button>
                        </div>
                        {state.error ? <p className="text-xs text-danger-700">{state.error}</p> : null}
                      </>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>

      </div>
    </Dialog>

    {specTarget ? (() => {
      const state = itemStates[specTarget.index];
      const skus = state?.skus ?? [];
      const colors = Array.from(new Set(skus.map((s) => splitSpec(s.sourceSkuSubName).color)));
      const colorSkus = skus.filter((s) => splitSpec(s.sourceSkuSubName).color === specTarget.color);
      const sizes = Array.from(new Set(colorSkus.map((s) => splitSpec(s.sourceSkuSubName).size)));
      const imgOf = (color: string) =>
        skus.find((s) => splitSpec(s.sourceSkuSubName).color === color)?.sourceImgUrl;
      const picked = skus.find((s) => {
        const parts = splitSpec(s.sourceSkuSubName);
        return parts.color === specTarget.color && parts.size === specTarget.size;
      });
      return (
        <Dialog
          open
          onOpenChange={(next) => { if (!next) setSpecTarget(null); }}
          title="选择采购规格"
          size="lg"
          footer={(
            <div className="flex items-center justify-end gap-2">
              <Button variant="secondary" onClick={() => setSpecTarget(null)}>取消</Button>
              <Button
                variant="primary"
                onClick={() => {
                  const idx = skus.findIndex((s) => {
                    const parts = splitSpec(s.sourceSkuSubName);
                    return parts.color === specTarget.color && parts.size === specTarget.size;
                  });
                  if (idx >= 0) setItem(specTarget.index, { skuIndex: idx });
                  setQtyMap((prev) => ({ ...prev, [specTarget.index]: specTarget.qty }));
                  setSpecTarget(null);
                }}
              >
                确定选中
              </Button>
            </div>
          )}
        >
          <div className="space-y-3">
            <div>
              <p className="mb-1 text-xs text-fg-secondary">颜色：</p>
              <div className="flex flex-wrap gap-2">
                {colors.map((color) => (
                  <button
                    key={color}
                    type="button"
                    onClick={() => {
                      const nextSizes = skus
                        .filter((s) => splitSpec(s.sourceSkuSubName).color === color)
                        .map((s) => splitSpec(s.sourceSkuSubName).size);
                      setSpecTarget({
                        ...specTarget,
                        color,
                        size: nextSizes.includes(specTarget.size) ? specTarget.size : (nextSizes[0] ?? ""),
                      });
                    }}
                    className={`flex items-center gap-1.5 rounded-sm border px-2 py-1 text-xs ${
                      specTarget.color === color
                        ? "border-brand-500 bg-brand-50 text-brand-700"
                        : "border-border text-fg hover:bg-surface-hover"
                    }`}
                  >
                    {imgOf(color) ? (
                      <img src={imgOf(color)} alt="" className="size-6 rounded object-cover" />
                    ) : null}
                    {color}
                  </button>
                ))}
              </div>
            </div>
            <div>
              <p className="mb-1 text-xs text-fg-secondary">尺码：</p>
              <div className="flex flex-wrap gap-2">
                {sizes.map((size) => (
                  <button
                    key={size}
                    type="button"
                    onClick={() => setSpecTarget({ ...specTarget, size })}
                    className={`rounded-sm border px-3 py-1 text-xs ${
                      specTarget.size === size
                        ? "border-brand-500 bg-brand-50 text-brand-700"
                        : "border-border text-fg hover:bg-surface-hover"
                    }`}
                  >
                    {size}
                  </button>
                ))}
              </div>
            </div>
            <div className="flex items-center gap-2 text-xs text-fg-secondary">
              <span>采购数量：</span>
              <Input
                size="sm"
                className="w-20"
                value={String(specTarget.qty)}
                onChange={(event) =>
                  setSpecTarget({ ...specTarget, qty: Number(event.target.value) || 1 })
                }
              />
              {picked?.sourcePrice ? <span className="text-fg">¥{picked.sourcePrice}</span> : null}
            </div>
          </div>
        </Dialog>
      );
    })() : null}
    </>
  );
}

export default PurchaseDialog;
