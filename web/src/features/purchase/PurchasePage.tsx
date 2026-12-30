// features/purchase —— 采购（2026-12-23）
//
// 一级 tab：订单 / 采购单（大一号）
// 二级 tab：妙手「订单处理」的分组（待处理 / 待打单发货 / 已发货 / 已完成 / 平台售后）
// 待处理里再分：全部 / 未采购 / 已采购（用采购记录按 platformOrderSn 对出来的）
//
// 一单一张卡片：状态、未采购标记、[平台·站点]、订单号在左；
// 包裹号 / 运单号（椭圆底，点击复制）、下单时间靠右。
// 商品标题一行截断，数量跟在标题后面（>1 标红）。

import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ChevronDown, RefreshCw, Send, ShoppingCart, Truck } from "lucide-react";
import { PageContent } from "@/components/layout";
import {
  Badge,
  Button,
  Card,
  Checkbox,
  Dialog,
  EmptyState,
  ErrorState,
  SkeletonTable,
  Tabs,
  Tooltip,
  tabId,
  tabPanelId,
  toast,
} from "@/components/ui";
import { Pagination } from "@/features/shared";
import { StatsPanel } from "@/features/purchase/StatsPanel";
import { cacheGet, cacheSet } from "@/features/purchase/purchaseCache";
import { ApiError, api, apiErrorMessage } from "@/lib/api";
import { useAuthStatus } from "@/lib/queries";

type PurchaseTab = "packages" | "orders" | "stats";

type PackageStatusTab =
  | "waitProcess"
  | "waitShip"
  | "waitReceiverConfirm"
  | "finished"
  | "cancelled";

const PACKAGE_STATUS_TABS: { value: PackageStatusTab; label: string }[] = [
  { value: "waitProcess", label: "待处理" },
  { value: "waitShip", label: "待打单发货" },
  { value: "waitReceiverConfirm", label: "已发货" },
  { value: "finished", label: "已完成" },
  { value: "cancelled", label: "平台售后" },
];

type PurchaseFilter = "all" | "notBought" | "bought";

// 统计日期标签配色：按日期散列挑色系，不同日期不同底色（2026-12-25）
const STAT_TAG_CLASSES = [
  "bg-brand-100 text-brand-700",
  "bg-success-100 text-success-700",
  "bg-warning-100 text-warning-700",
  "bg-danger-100 text-danger-700",
  "bg-info-100 text-info-700",
];
const statTagClass = (tag: string): string => {
  let hash = 0;
  for (let index = 0; index < tag.length; index += 1) {
    hash = (hash * 31 + tag.charCodeAt(index)) % 9973;
  }
  return STAT_TAG_CLASSES[hash % STAT_TAG_CLASSES.length];
};

interface PurchaseListResponse {
  accountId: string;
  page: number;
  pageSize: number;
  total: number | null;
  list: Record<string, unknown>[];
  /** 待处理的全量「全部 / 未采购 / 已采购」计数（与 list 同源同刻，2026-12-26） */
  waitProcessSplit?: { all?: number; notBought?: number; bought?: number } | null;
  raw: unknown;
}

interface PackageItem {
  picUrl?: string;
  title?: string;
  skuSubName?: string;
  quantity?: number;
  originalPrice?: number;
  discountedPrice?: number;
  platformSkuId?: string;
  platformItemId?: string;
  platformOuterSkuId?: string;
}

interface PackageRow {
  appPackageNo?: string;
  opOrderPackageId?: number;
  platformName?: string;
  siteName?: string;
  appPackageStatus?: string;
  appPackageStatusText?: string;
  logisticsNo?: string;
  fulfillmentType?: string;
  shopId?: string | number;
  items?: PackageItem[];
  consigneeInfo?: { country?: string; countryName?: string; state?: string; city?: string };
  purchase?: { purchased?: boolean; shipped?: boolean; purchaseOrderSn?: string };
  ownerName?: string;
  ownerId?: string;
  statTag?: string;
  orderInfo?: {
    platformOrderSn?: string;
    currency?: string;
    payAmount?: number;
    orderAmount?: number;
    gmtOrderStart?: string;
    gmtLastDelivery?: string;
    gmtRefund?: string;
    gmtDelivery?: string;
    exchangeRate?: number;
    paymentMethod?: string;
    buyerMessage?: string;
    /** TikTok 官方仓为 FD-MY02 这类；卖家自建仓是「奥皇云仓…」 */
    platformWarehouseName?: string;
  };
}



interface TabCounts {
  counts: Record<string, number | null>;
  waitProcessSplit: { notBought?: number; boughtUnshipped?: number; bought?: number } | null;
}


/** 妙手在金额后面标对应人民币：VND73306(¥18.89)。
 *  orderInfo.exchangeRate 是「1 人民币 = N 外币」（VND 3881.73），所以人民币 = 金额 / 汇率。 */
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

interface PurchaseRecord {
  purchaseOrderSn?: string;
  purchaseOrderSeller?: string;
  purchaseOrderPayment?: string;
  purchaseOrderShippingFee?: string;
  waybillCode?: string;
  purchasePlatformName?: string;
  gmtPurchaseOrderStart?: string;
  purchaseOrderPackages?: { gmtShip?: string; logisticsName?: string }[];
  opOrderPackageList?: { platformOrderSn?: string }[];
  purchaseItems?: { sourceTitle?: string; sourceSkuSubName?: string; sourceUnitPrice?: string; sourceQuantity?: string }[];
}

const PURCHASE_RECORD_COLUMNS = [
  "采购单号", "供应商", "采购价", "运费", "运单号", "发货时间", "关联订单", "采购平台", "下单时间",
];

function flattenPurchaseRecord(rec: PurchaseRecord): Record<string, string> {
  const pkgs = rec.purchaseOrderPackages ?? [];
  const ship = pkgs.find((item) => item.gmtShip)?.gmtShip ?? "";
  const orders = (rec.opOrderPackageList ?? [])
    .map((item) => item.platformOrderSn)
    .filter(Boolean)
    .join(", ");
  return {
    采购单号: rec.purchaseOrderSn ?? "—",
    供应商: rec.purchaseOrderSeller ?? "—",
    采购价: rec.purchaseOrderPayment ?? "—",
    运费: rec.purchaseOrderShippingFee ?? "—",
    运单号: rec.waybillCode || "—",
    发货时间: ship || "—",
    关联订单: orders || "—",
    采购平台: rec.purchasePlatformName ?? "—",
    下单时间: rec.gmtPurchaseOrderStart ?? "—",
  };
}


export function PurchasePage() {
  const navigate = useNavigate();
  const statusQuery = useAuthStatus();
  // 采购页的账号下拉只列「配了 MCP 密钥」的账号（2026-12-23 目前只有刘苓苓）。
  const [mcpAccounts, setMcpAccounts] = useState<{ accountId: string; name: string; hint: string }[]>([]);
  // 多选账号：全部 / 勾一个 / 勾多个（订单前面会带上账号名区分）
  // 2026-12-26：选中的账号自动存本机 —— 订单/统计切来切去、下次打开还是这些人
  const [accountIds, setAccountIds] = useState<string[]>(() => {
    try {
      const raw = localStorage.getItem("purchase_accounts");
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed)
        ? parsed.filter((item): item is string => typeof item === "string")
        : [];
    } catch {
      return [];
    }
  });
  const accountId = accountIds.length > 0 ? accountIds.join(",") : null;
  const [accountMenuOpen, setAccountMenuOpen] = useState(false);
  const accountMenuRef = useRef<HTMLDivElement>(null);
  const allAccountsSelected =
    mcpAccounts.length > 0 && accountIds.length === mcpAccounts.length;
  useEffect(() => {
    if (!accountMenuOpen) return;
    const handler = (event: MouseEvent): void => {
      if (!accountMenuRef.current?.contains(event.target as Node)) setAccountMenuOpen(false);
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [accountMenuOpen]);

  useEffect(() => {
    try {
      localStorage.setItem("purchase_accounts", JSON.stringify(accountIds));
    } catch {
      /* 存不进去不影响使用 */
    }
  }, [accountIds]);

  const [tab, setTab] = useState<PurchaseTab>("packages");
  // 统计只能选一个人（与订单的多选互不影响，单独记一个）
  const [statsAccountId, setStatsAccountId] = useState<string>("");
  useEffect(() => {
    try {
      const saved = localStorage.getItem("purchase_stats_account") ?? "";
      if (saved) setStatsAccountId(saved);
    } catch {
      /* ignore */
    }
  }, []);
  useEffect(() => {
    try {
      if (statsAccountId) localStorage.setItem("purchase_stats_account", statsAccountId);
    } catch {
      /* ignore */
    }
  }, [statsAccountId]);
  useEffect(() => {
    if (mcpAccounts.length === 0) return;
    if (statsAccountId && mcpAccounts.some((item) => item.accountId === statsAccountId)) return;
    const fallback = accountIds.find((id) => mcpAccounts.some((item) => item.accountId === id))
      ?? mcpAccounts[0]?.accountId ?? "";
    if (fallback) setStatsAccountId(fallback);
  }, [mcpAccounts, accountIds, statsAccountId]);
  const accountLabel = tab === "stats"
    ? (mcpAccounts.find((item) => item.accountId === statsAccountId)?.name ?? "选择账号")
    : allAccountsSelected
      ? "全部"
      : accountIds.length === 0
        ? "选择账号"
        : accountIds.length === 1
          ? (mcpAccounts.find((item) => item.accountId === accountIds[0])?.name ?? "选择账号")
          : `已选 ${accountIds.length} 个账号`;
  const [statusTab, setStatusTab] = useState<PackageStatusTab>("waitProcess");
  const [purchaseFilter, setPurchaseFilter] = useState<PurchaseFilter>("all");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [data, setData] = useState<PurchaseListResponse | null>(null);
  const [tabCounts, setTabCounts] = useState<TabCounts>({ counts: {}, waitProcessSplit: null });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState<string>("");
  const [shopMap, setShopMap] = useState<Record<string, { isCb?: number | string }>>({});
  // 剩发/取消倒计时到秒，每秒刷新（妙手就是这样）
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const countdown = (deadline: string): string => {
    const target = new Date(deadline.replace(" ", "T")).getTime();
    if (!Number.isFinite(target)) return "—";
    const diff = target - now;
    if (diff <= 0) return "已超时";
    const days = Math.floor(diff / 86_400_000);
    const hours = Math.floor((diff % 86_400_000) / 3_600_000);
    const minutes = Math.floor((diff % 3_600_000) / 60_000);
    const seconds = Math.floor((diff % 60_000) / 1000);
    return `${days}天${String(hours).padStart(2, "0")}小时${String(minutes).padStart(2, "0")}分${String(seconds).padStart(2, "0")}秒`;
  };

  /** 妙手的「取消」倒计时 = 下单日期 + 7 天的 23:59:59（截图对得上：
   *  下单 2026-12-22 23:31:26 → 取消截止 2026-12-29 23:59:59）。 */
  const cancelDeadline = (orderStart?: string): string => {
    if (!orderStart) return "";
    const date = new Date(orderStart.replace(" ", "T"));
    if (!Number.isFinite(date.getTime())) return "";
    date.setDate(date.getDate() + 7);
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, "0");
    const d = String(date.getDate()).padStart(2, "0");
    return `${y}-${m}-${d} 23:59:59`;
  };
  const [bulkApplying, setBulkApplying] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [trackingDialog, setTrackingDialog] = useState<{ title: string; rows: { time: string; text: string }[] } | null>(null);

  useEffect(() => {
    let alive = true;
    void api
      .get<{ accounts: { accountId: string; name: string; hint: string }[] }>("/mcp/accounts")
      .then((result) => {
        if (!alive) return;
        const list = result.accounts ?? [];
        setMcpAccounts(list);
        setAccountIds((prev) => {
          const saved = prev.filter((id) => list.some((item) => item.accountId === id));
          if (saved.length > 0) return saved;
          const current = statusQuery.data?.accountId ?? null;
          if (current && list.some((item) => item.accountId === current)) return [current];
          return list[0] ? [list[0].accountId] : [];
        });
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [statusQuery.data?.accountId]);



  // 店铺（跨境/本土）→ 内 / 海 小标
  useEffect(() => {
    if (!accountId) return;
    void api
      .get<{ shops: Record<string, { isCb?: number | string }> }>("/purchase/shops", {
        query: { accountId }, timeoutMs: 60_000,
      })
      .then((result) => setShopMap(result.shops ?? {}))
      .catch(() => setShopMap({}));
  }, [accountId]);

  const loadCounts = useCallback(async (refresh = false): Promise<void> => {
    if (!accountId) return;
    const cacheKey = `purchase:counts:${accountId}`;
    const cached = refresh ? null : cacheGet<TabCounts>(cacheKey);
    if (cached) {
      setTabCounts({
        counts: cached.counts ?? {},
        waitProcessSplit: cached.waitProcessSplit ?? null,
      });
    }
    try {
      const result = await api.get<TabCounts>("/purchase/package-tabs", {
        query: { accountId, ...(refresh ? { refresh: true } : {}) },
        timeoutMs: 180_000,
      });
      cacheSet(cacheKey, result);
      setTabCounts({ counts: result.counts ?? {}, waitProcessSplit: result.waitProcessSplit ?? null });
    } catch {
      /* 计数失败不影响列表 */
    }
  }, [accountId]);

  const load = useCallback(async (force = false): Promise<void> => {
    if (!accountId || tab === "stats") return;
    const cacheKey = `purchase:list:${accountId}|${tab}|${statusTab}|${purchaseFilter}|${page}|${pageSize}`;
    const cached = force ? null : cacheGet<PurchaseListResponse>(cacheKey);
    // 先用上次的数据渲染（离开采购页再回来也一样，模块缓存不随组件卸载丢失），
    // 接口回来再覆盖
    if (cached) {
      setData(cached);
      setLoading(false);
    } else {
      setLoading(true);
    }
    setError(null);
    try {
      const result = await api.get<PurchaseListResponse>(
        tab === "packages" ? "/purchase/packages" : "/purchase/orders",
        {
          query: {
            page,
            pageSize,
            accountId,
            // 「未采购 / 已采购」在服务端筛（2026-12-26）：前端只筛当前页会和
            // 上面那排计数（全量）对不上，出现「没订单却显示 19」。
            ...(tab === "packages" ? { tab: statusTab, purchaseFilter } : {}),
            ...(force && tab === "packages" ? { refresh: true } : {}),
          },
          timeoutMs: 120_000,
        },
      );
      cacheSet(cacheKey, result);
      setData(result);
    } catch (caught) {
      setError(caught);
      if (!cached) setData(null);
    } finally {
      setLoading(false);
    }
  }, [accountId, page, pageSize, tab, statusTab, purchaseFilter]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => { void loadCounts(); }, [loadCounts]);

  // 后台预热其它状态 tab：切过去直接用缓存，不用等接口
  useEffect(() => {
    if (!accountId || tab !== "packages") return;
    const others = PACKAGE_STATUS_TABS.map((item) => item.value).filter((value) => value !== statusTab);
    let cancelled = false;
    void (async () => {
      for (const value of others) {
        if (cancelled) return;
        const cacheKey = `purchase:list:${accountId}|packages|${value}|all|1|${pageSize}`;
        if (cacheGet<PurchaseListResponse>(cacheKey)) continue;
        try {
          const result = await api.get<PurchaseListResponse>("/purchase/packages", {
            query: { page: 1, pageSize, accountId, tab: value },
            timeoutMs: 120_000,
          });
          cacheSet(cacheKey, result);
        } catch {
          /* 预热失败无所谓 */
        }
      }
    })();
    return () => { cancelled = true; };
  }, [accountId, tab, statusTab, pageSize]);

  const rows = data?.list ?? [];
  const allPackages = (tab === "packages" ? (rows as unknown as PackageRow[]) : []);
  // 待处理的全量计数（与 list 同一批行、同一时刻；2026-12-26）。
  // 采购记录没注解上时后端给 null → 整排筛选都不显示，宁可不显示也不显示错的。
  const split = data?.waitProcessSplit ?? null;
  // 注解失败（split=null）时这排筛选没有意义：回到「全部」，避免「筛选还在、列表没筛」。
  useEffect(() => {
    if (tab === "packages" && statusTab === "waitProcess" && data
      && !split && purchaseFilter !== "all") {
      setPurchaseFilter("all");
    }
  }, [tab, statusTab, data, split, purchaseFilter]);
  // 「未采购 / 已采购」由服务端筛（2026-12-26）：前端只在当前页筛会和全量计数打架。
  const packages = allPackages;

  const missingKey = error instanceof ApiError && error.code === "MCP_KEY_INVALID";
  const total = data?.total ?? rows.length;

  const applyTracking = async (pkg: PackageRow): Promise<void> => {
    if (!accountId || !pkg.opOrderPackageId) return;
    setBusy(`apply-${pkg.opOrderPackageId}`);
    try {
      await api.post("/purchase/packages/apply-tracking", {
        accountId,
        opOrderPackageIds: [pkg.opOrderPackageId],
      }, { timeoutMs: 120_000 });
      toast.success("已提交申请运单号", { description: pkg.appPackageNo });
      // 申请后立刻绕过缓存重拉（不然还是旧数据，看起来像没生效）
      await load(true);
      await loadCounts(true);
    } catch (caught) {
      toast.error("申请运单号失败", { description: apiErrorMessage(caught) });
    } finally {
      setBusy("");
    }
  };

  const selectedPackages = (): PackageRow[] =>
    packages.filter((pkg, index) => selected.has(String(pkg.opOrderPackageId ?? index)));

  const bulkApply = async (): Promise<void> => {
    if (!accountId) return;
    setBulkApplying(true);
    try {
      // 只申请「还没有运单号」的包裹：已经有运单号的一个都不碰
      const picked = selectedPackages().filter((pkg) => !pkg.logisticsNo && pkg.opOrderPackageId);
      if (picked.length > 0) {
        await api.post("/purchase/packages/apply-tracking", {
          accountId,
          opOrderPackageIds: picked.map((pkg) => pkg.opOrderPackageId),
        }, { timeoutMs: 180_000 });
        toast.success(`已申请 ${picked.length} 个包裹的运单号`);
      } else {
        const result = await api.post<{ applied: number; message?: string }>(
          "/purchase/packages/apply-missing-tracking",
          { accountId },
          { timeoutMs: 180_000 },
        );
        if (result.applied > 0) {
          toast.success(`已申请 ${result.applied} 个包裹的运单号`);
        } else {
          toast.info(result.message || "待处理里没有缺少运单号的包裹");
        }
      }
      setSelected(new Set());
      await load(true);
      await loadCounts(true);
    } catch (caught) {
      toast.error("申请运单号失败", { description: apiErrorMessage(caught) });
    } finally {
      setBulkApplying(false);
    }
  };

  const showTracking = async (pkg: PackageRow): Promise<void> => {
    if (!accountId || !pkg.opOrderPackageId) return;
    setBusy(`track-${pkg.opOrderPackageId}`);
    try {
      const result = await api.post<{ result: { data?: { trackingInfoList?: { descriptionCn?: string; description?: string; gmtCreate?: string }[] } } }>(
        "/purchase/packages/tracking",
        { accountId, opOrderPackageId: pkg.opOrderPackageId },
        { timeoutMs: 120_000 },
      );
      const list = result.result?.data?.trackingInfoList ?? [];
      setTrackingDialog({
        title: `物流轨迹 · ${pkg.appPackageNo ?? ""}`,
        rows: list.map((item) => ({
          time: String(item.gmtCreate ?? ""),
          text: String(item.descriptionCn || item.description || ""),
        })),
      });
    } catch (caught) {
      toast.error("获取物流轨迹失败", { description: apiErrorMessage(caught) });
    } finally {
      setBusy("");
    }
  };


  const renderPackageCard = (pkg: PackageRow, index: number) => {
    const order = pkg.orderInfo ?? {};
    const items = pkg.items ?? [];
    const currency = order.currency;
    const rate = order.exchangeRate;
    const id = pkg.opOrderPackageId ?? index;
    const canApply = pkg.appPackageStatus === "wait_seller_send";
    const purchased = Boolean(pkg.purchase?.purchased);
    const shopInfo = pkg.shopId != null ? shopMap[String(pkg.shopId)] : undefined;
    // 内 / 海 看包裹上的平台仓名（2026-12-30）：店铺的 isCb 三个店都是 1，一律判成「内」；
    // TikTok 官方仓（FD-MY02 这种）货在海外仓、本地发货 = 海；「奥皇云仓…」是国内集货仓 = 内。
    const warehouseName = String(order.platformWarehouseName ?? "").trim();
    const warehouseBadge = warehouseName
      ? (/^fd/i.test(warehouseName) || warehouseName.includes("官方") ? "海" : "内")
      : (shopInfo ? (Number(shopInfo.isCb) === 1 ? "内" : "海") : "");
    const showCountdown = statusTab === "waitProcess" || statusTab === "waitShip";
    // 已发货（wait_receiver_confirm）/ 已完成（finished）才算发出去了，才有物流轨迹
    const isShipped = pkg.appPackageStatus === "wait_receiver_confirm" || pkg.appPackageStatus === "finished";
    return (
      <div key={`${pkg.appPackageNo ?? id}-${index}`} className="border-b border-border-subtle p-4 last:border-0">
        {/* 顶部：状态 + 平台 + 订单号 + 操作按钮（妙手把按钮放订单最上面，小一号） */}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          <Checkbox
            size="sm"
            checked={selected.has(String(id))}
            onChange={(checked) => {
              setSelected((prev) => {
                const next = new Set(prev);
                if (checked) next.add(String(id));
                else next.delete(String(id));
                return next;
              });
            }}
            aria-label="选择订单"
          />
          {/* 待处理里只看采购状态：没采购显示「未采购」，采购了显示「待发货」
              （负责人 2026-12-23：不要两个徽标并排）。其他 tab 仍显示包裹状态。 */}
          {statusTab === "waitProcess" ? (
            purchased ? (
              <Badge variant="warning">待发货</Badge>
            ) : (
              <Badge variant="danger">未采购</Badge>
            )
          ) : (
            <Badge
              variant={
                pkg.appPackageStatus === "cancelled"
                  ? "neutral"
                  : (pkg.appPackageStatus === "wait_receiver_confirm" || pkg.appPackageStatus === "finished")
                    ? "success"
                    : "warning"
              }
            >
              {pkg.appPackageStatusText ?? pkg.appPackageStatus ?? "—"}
            </Badge>
          )}
          {accountIds.length > 1 && pkg.ownerName ? (
            <span className="text-fg-secondary">{pkg.ownerName}</span>
          ) : null}
          <span className="text-fg-secondary">
            [{pkg.platformName ?? "—"}·{pkg.siteName ?? "—"}]
          </span>
          <span className="font-mono text-fg">{order.platformOrderSn ?? "—"}</span>
          {warehouseBadge ? (
            <Tooltip
              content={
                (warehouseBadge === "内"
                  ? "国内仓库（货在国内，发海外）"
                  : "海外仓库（货在海外，本地发货）") + (warehouseName ? ` · ${warehouseName}` : "")
              }
              side="top"
            >
              <span className="inline-block cursor-help rounded-sm bg-warning-100 px-1 text-[11px] text-warning-700">
                {warehouseBadge}
              </span>
            </Tooltip>
          ) : null}
          {pkg.statTag ? (
            <span
              title={`统计日期：${pkg.statTag}`}
              className={`inline-block rounded-sm px-1 text-[11px] ${statTagClass(pkg.statTag)}`}
            >
              {pkg.statTag.slice(5)}
            </span>
          ) : null}

          <span className="ml-auto flex flex-wrap items-center gap-1.5">
            {/* 申请运单号只在待处理、待打单发货显示；没运单号才显示 */}
            {showCountdown && !pkg.logisticsNo ? (
              <Button
                size="sm"
                variant="secondary"
                className="h-6 px-2 text-[12px]"
                loading={busy === `apply-${id}`}
                loadingText="申请中"
                disabled={!canApply || Boolean(busy)}
                onClick={() => void applyTracking(pkg)}
              >
                <Send className="size-3" /> 申请运单号
              </Button>
            ) : null}
            {/* 只有已发货 / 已完成才有物流轨迹 */}
            {isShipped ? (
              <Button
                size="sm"
                variant="secondary"
                className="h-6 px-2 text-[12px]"
                loading={busy === `track-${id}`}
                loadingText="查询中"
                disabled={Boolean(busy)}
                onClick={() => void showTracking(pkg)}
              >
                <Truck className="size-3" /> 物流轨迹
              </Button>
            ) : null}
          </span>
        </div>

        <div className="mt-3 flex gap-4">
          {/* 产品信息 */}
          <div className="min-w-0 flex-1 space-y-2">
            {items.length === 0 ? (
              <p className="text-xs text-fg-muted">这个包裹没有商品明细</p>
            ) : items.map((item, itemIndex) => {
              const quantity = Number(item.quantity ?? 0);
              return (
                <div key={itemIndex} className="flex gap-3">
                  {item.picUrl ? (
                    <img
                      src={item.picUrl}
                      alt=""
                      className="size-16 shrink-0 rounded-md border border-border object-cover"
                      loading="lazy"
                      referrerPolicy="no-referrer"
                    />
                  ) : (
                    <div className="size-16 shrink-0 rounded-md border border-border bg-canvas-inset" />
                  )}
                  <div className="min-w-0 max-w-[420px] flex-1">
                    {/* 标题和数量必须分开两个元素：放在同一个 truncate 里，
                        标题一长就把数量一起截掉（2026-12-23 负责人截图）。
                        整块再限宽 420px：不限宽的话标题会一路铺到行尾。 */}
                    <div className="flex items-baseline gap-2">
                      <p
                        className="min-w-0 flex-1 truncate text-[13px] leading-5 text-fg"
                        title={item.title ?? ""}
                      >
                        {item.title ?? "—"}
                      </p>
                      <span
                        className={`shrink-0 text-[17px] font-bold ${
                          quantity > 1 ? "text-danger-700" : "text-fg"
                        }`}
                      >
                        ×{quantity}
                      </span>
                    </div>
                    <p className="mt-1 text-xs text-fg-muted">产品规格：{item.skuSubName ?? "—"}</p>
                    <p className="text-xs text-fg-muted">
                      产品单价：{moneyWithCny(item.discountedPrice ?? item.originalPrice, currency, rate)}
                    </p>
                    <p className="text-xs text-fg-muted">平台SKU：{item.platformSkuId ?? "—"}</p>
                  </div>
                </div>
              );
            })}
          </div>

          {/* 时间：妙手是「下单 / 剩发 / 取消」，倒计时到秒、实时刷新。
              已发货 / 已完成 / 平台售后 不再显示剩发和取消计时。 */}
          <div className="w-[170px] shrink-0 space-y-0.5 text-right text-xs leading-5">
            {order.gmtOrderStart ? (
              <p className="text-fg-muted">
                下单：<span className="text-fg">{order.gmtOrderStart}</span>
              </p>
            ) : null}
            {showCountdown && order.gmtLastDelivery ? (
              <p className="text-fg-muted">
                剩发：<span className="text-danger-700">{countdown(order.gmtLastDelivery)}</span>
              </p>
            ) : null}
            {showCountdown && order.gmtOrderStart ? (
              <p className="text-fg-muted">
                取消：<span className="text-danger-700">{countdown(cancelDeadline(order.gmtOrderStart))}</span>
              </p>
            ) : null}
          </div>
        </div>
      </div>
    );
  };

  // 计数跟列表同源（2026-12-26）：都取自 `/purchase/packages` 的同一批行，
  // 不再用另一次查询的 `package-tabs`（那边有独立 60 秒缓存，会和列表打架）。
  const filterChips: { key: PurchaseFilter; label: string; count: number | undefined }[] = [
    { key: "all", label: "全部", count: split?.all },
    { key: "notBought", label: "未采购", count: split?.notBought },
    { key: "bought", label: "已采购", count: split?.bought },
  ];

  return (
    <PageContent width="table" padding="px-6 pb-6 pt-3">
      <Tabs
        value={tab}
        onChange={(value) => { setTab(value as PurchaseTab); setPage(1); }}
        idBase="purchase"
        items={[
          { value: "packages", label: <span className="text-[15px] font-semibold">订单</span> },
          { value: "stats", label: <span className="text-[15px] font-semibold">统计</span> },
        ]}
        extra={mcpAccounts.length > 0 ? (
          <div ref={accountMenuRef} className="relative">
            <button
              type="button"
              aria-label="MCP 账号"
              aria-haspopup="listbox"
              aria-expanded={accountMenuOpen}
              onClick={() => setAccountMenuOpen((prev) => !prev)}
              className="flex h-7 w-[148px] cursor-pointer items-center justify-between gap-2 rounded-md border border-border bg-surface px-2.5 text-left text-[13px] text-fg"
            >
              <span className="truncate">{accountLabel}</span>
              <ChevronDown
                aria-hidden
                className={`size-4 shrink-0 text-fg-muted transition-transform duration-[140ms] ${accountMenuOpen ? "rotate-180" : ""}`}
                strokeWidth={1.75}
              />
            </button>
            {accountMenuOpen ? (
              <div
                role="listbox"
                className="absolute left-0 right-0 top-[calc(100%+4px)] z-40 overflow-hidden rounded-md border border-border bg-elevated shadow-2"
              >
                {tab === "packages" ? (
                  <div className="p-1">
                    <label className="flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-[13px] hover:bg-surface-hover">
                      <Checkbox
                        size="sm"
                        checked={allAccountsSelected}
                        onChange={(checked) => {
                          setAccountIds(checked ? mcpAccounts.map((item) => item.accountId) : []);
                          setPage(1);
                        }}
                      />
                      <span>全部</span>
                    </label>
                  </div>
                ) : null}
                <div className="border-t border-border-subtle p-1">
                  {mcpAccounts.map((item) => (
                    <label
                      key={item.accountId}
                      className="flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-[13px] hover:bg-surface-hover"
                    >
                      <Checkbox
                        size="sm"
                        checked={tab === "stats"
                          ? statsAccountId === item.accountId
                          : accountIds.includes(item.accountId)}
                        onChange={(checked) => {
                          if (tab === "stats") {
                            // 统计只能选一个人：点另一个 = 自动切过去
                            if (checked) setStatsAccountId(item.accountId);
                          } else {
                            setAccountIds((prev) =>
                              checked
                                ? prev.includes(item.accountId) ? prev : [...prev, item.accountId]
                                : prev.filter((x) => x !== item.accountId),
                            );
                          }
                          setPage(1);
                        }}
                      />
                      <span className="truncate">{item.name}</span>
                    </label>
                  ))}
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      />

      {tab === "stats" ? (
        <StatsPanel
          accountId={statsAccountId || null}
          accountsLabel={mcpAccounts
            .filter((item) => item.accountId === statsAccountId)
            .map((item) => item.name)
            .join("、")}
        />
      ) : null}

      {tab === "packages" ? (
        <>
          <Tabs
            value={statusTab}
            onChange={(value) => { setStatusTab(value as PackageStatusTab); setPage(1); setPurchaseFilter("all"); }}
            idBase="purchase-status"
            items={PACKAGE_STATUS_TABS.map((item) => ({
              value: item.value,
              label: <span className="text-[13px]">{item.label}</span>,
              count: item.value === "waitProcess" && statusTab === "waitProcess" && split
                ? (split.all ?? null)
                : (tabCounts.counts[item.value] ?? null),
            }))}
          />

          {statusTab === "waitProcess" && split ? (
            <div className="flex flex-wrap items-center gap-1">
              {filterChips.map((chip) => {
                const active = purchaseFilter === chip.key;
                return (
                  <button
                    key={chip.key}
                    type="button"
                    onClick={() => { setPurchaseFilter(chip.key); setPage(1); }}
                    className={`flex h-7 items-center gap-1.5 rounded-md px-2.5 text-xs transition-colors duration-fast ${
                      active
                        ? "bg-brand-50 font-medium text-brand-700"
                        : "text-fg-secondary hover:bg-surface-hover"
                    }`}
                  >
                    {chip.label}
                    {typeof chip.count === "number" ? (
                      <span className="num text-[11px] text-fg-muted">{chip.count}</span>
                    ) : null}
                  </button>
                );
              })}
            </div>
          ) : null}

          {statusTab === "waitProcess" || statusTab === "waitShip" ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                loading={bulkApplying}
                loadingText="申请中"
                onClick={() => void bulkApply()}
              >
                申请运单号
              </Button>
            </div>
          ) : null}
        </>
      ) : null}

      {tab === "stats" ? null : (
      <div
        role="tabpanel"
        id={tabPanelId("purchase", tab)}
        aria-labelledby={tabId("purchase", tab)}
        className="contents"
      >
        <Card padding="none">
          {loading ? (
            <SkeletonTable rows={6} columns={["w-16", "flex-1", "w-[120px]"]} />
          ) : !accountId ? (
            mcpAccounts.length > 0 ? (
              <EmptyState
                icon={<ShoppingCart strokeWidth={1.5} />}
                title="先勾选账号"
                description="右上角账号下拉里勾上要看哪个账号的订单。"
              />
            ) : (
              <EmptyState
                icon={<ShoppingCart strokeWidth={1.5} />}
                title="还没有账号配置妙手 MCP 密钥"
                description="采购和订单走妙手 MCP 通道，需要先到「连接妙手」给账号填一次 MCP 密钥。"
                action={{ label: "去连接妙手", onClick: () => navigate("/unlock") }}
              />
            )
          ) : missingKey ? (
            <EmptyState
              icon={<ShoppingCart strokeWidth={1.5} />}
              title="还没有配置妙手 MCP 密钥"
              description="采购和订单走妙手 MCP 通道，需要先到「连接妙手」给账号填一次 MCP 密钥。"
              action={{ label: "去连接妙手", onClick: () => navigate("/unlock") }}
            />
          ) : error ? (
            <ErrorState
              title="加载失败"
              description={apiErrorMessage(error)}
              errorCode={error instanceof ApiError ? error.code : null}
              onRetry={() => void load()}
              retrying={loading}
            />
          ) : packages.length === 0 && tab === "packages" ? (
            <EmptyState
              icon={<ShoppingCart strokeWidth={1.5} />}
              title={purchaseFilter === "all" ? "这个分组没有订单" : "这个筛选项下没有订单"}
            />
          ) : rows.length === 0 ? (
            <EmptyState
              icon={<ShoppingCart strokeWidth={1.5} />}
              title="还没有采购单"
              description="采购单是向供应商下的单，妙手「采购」页里建过才会出现在这里。"
            />
          ) : tab === "packages" ? (
            <div>{packages.map((pkg, index) => renderPackageCard(pkg, index))}</div>
          ) : (
            <div className="w-full overflow-x-auto">
              <table className="w-full border-collapse text-sm">
                <thead>
                  <tr className="h-10 bg-canvas-inset/85">
                    {PURCHASE_RECORD_COLUMNS.map((label) => (
                      <th
                        key={label}
                        className="whitespace-nowrap border-b border-border px-3 text-left text-xs font-medium text-fg-muted first:pl-4 last:pr-4"
                      >
                        {label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, index) => {
                    const flat = flattenPurchaseRecord(row as unknown as PurchaseRecord);
                    return (
                      <tr
                        key={String(row.purchaseOrderSn ?? index)}
                        className="border-b border-border-subtle transition-colors duration-fast last:border-0 hover:bg-surface-hover"
                      >
                        {PURCHASE_RECORD_COLUMNS.map((label) => (
                          <td
                            key={label}
                            className="max-w-[280px] truncate px-3 py-2.5 text-[13px] text-fg first:pl-4 last:pr-4"
                            title={flat[label]}
                          >
                            {flat[label]}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        {!missingKey && !error && rows.length > 0 ? (
          <Pagination
            page={page}
            pageSize={pageSize}
            total={total}
            hasMore={rows.length >= pageSize}
            pageSizeOptions={[
              { value: 20, label: "20 条" },
              { value: 50, label: "50 条" },
              { value: 100, label: "100 条" },
            ]}
            onPageChange={(next) => setPage(next)}
            onPageSizeChange={(next) => { setPageSize(next); setPage(1); }}
            disabled={loading}
            extra={(
              <Button
                variant="ghost"
                size="sm"
                loading={loading}
                loadingText="刷新中"
                onClick={() => { void load(true); void loadCounts(true); }}
              >
                <RefreshCw className="size-3.5" /> 刷新
              </Button>
            )}
          />
        ) : null}
      </div>
      )}

      <Dialog
        open={trackingDialog !== null}
        onOpenChange={(open) => { if (!open) setTrackingDialog(null); }}
        title={trackingDialog?.title ?? "物流轨迹"}
        size="md"
      >
        {trackingDialog && trackingDialog.rows.length > 0 ? (
          <ul className="space-y-3">
            {trackingDialog.rows.map((row, index) => (
              <li key={index} className="flex gap-3 text-[13px]">
                <span className="w-[136px] shrink-0 font-mono text-xs text-fg-muted">{row.time}</span>
                <span className="text-fg">{row.text}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-[13px] text-fg-secondary">还没有物流轨迹。</p>
        )}
      </Dialog>
    </PageContent>
  );
}

export default PurchasePage;
