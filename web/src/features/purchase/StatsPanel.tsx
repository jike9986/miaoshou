// features/purchase —— 统计（2026-12-24）
//
// 挂在采购页「订单」右边的 tab 上（不是单独菜单）。
// 上半部分「产品选择」：加号方框 + 已选产品图片卡片（不显示标题），一行排不下横向滑。
//   点加号 → 弹窗选产品；选完按账号记在本机，下次打开默认就是这几个。
// 下半部分：统计数据（款号 → 颜色 → 尺码*数量 → N双 货代id），每个款式单独复制。
//   「打标签」= 本地记今天 + 妙手包裹本地备注写当天日期；「统计历史」弹窗看每次打标签的记录。
import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, Copy, History, Plus, X } from "lucide-react";
import { RemoteImage } from "@/features/shared/RemoteImage";
import {
  Button,
  Checkbox,
  Dialog,
  EmptyState,
  Input,
  SkeletonRows,
  toast,
} from "@/components/ui";
import { api, apiErrorMessage } from "@/lib/api";
import { cn } from "@/lib/utils";
import { cacheGet, cacheSet } from "@/features/purchase/purchaseCache";
import {
  copyImageToClipboard,
  measureTextWidth,
  renderTextImage,
  type ImageLine,
} from "@/features/purchase/statsImage";

interface ProductRow {
  platformItemId: string;
  title: string;
  picUrl: string;
  code: string;
  price: number;
  currency: string;
  quantity: number;
  colors: string[];
}

interface StatsColor {
  color: string;
  sizes: { size: string; count: number }[];
}

interface StatsStyle {
  title: string;
  code: string;
  total: number;
  colors: StatsColor[];
}

interface HistoryStyle {
  name: string;
  code: string;
  total: number;
  colors: StatsColor[];
}

interface HistoryRow {
  at: string;
  day: string;
  accountId: string;
  accountName: string;
  total: number;
  amount?: number;
  userId: string;
  packages: number;
  styles: HistoryStyle[];
}

interface StatsResponse {
  total: number;
  amount: number;
  currency: string;
  rate: number;
  styles: StatsStyle[];
  packages: { accountId: string; opOrderPackageId: string }[];
}

const todayText = (): string => {
  const now = new Date();
  const pad = (value: number): string => String(value).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
};

interface FrozenStat {
  day: string;
  at: string;
  stats: StatsResponse;
}

const frozenKey = (accountId: string): string => `stats_frozen:${accountId}`;

const readFrozen = (accountId: string): FrozenStat | null => {
  try {
    const raw = localStorage.getItem(frozenKey(accountId));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && parsed.stats ? parsed as FrozenStat : null;
  } catch {
    return null;
  }
};

const userIdKey = (accountId: string): string => `stats_user_id:${accountId}`;
const productsKey = (accountId: string): string => `stats_products:${accountId}`;
const colorNamesKey = (accountId: string): string => `stats_color_names:${accountId}`;
const namesKey = (accountId: string): string => `stats_names:${accountId}`;
const pricesKey = (accountId: string): string => `stats_prices:${accountId}`;
const cardsKey = (accountId: string): string => `stats_cards:${accountId}`;

/** 卡片快照：产品不在当前订单里了也要显示图片/名字 */
const readCardSnaps = (accountId: string): Record<string, { title: string; picUrl: string; code: string }> => {
  try {
    const raw = localStorage.getItem(cardsKey(accountId));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
};

const readPrices = (accountId: string): Record<string, string> => {
  try {
    const raw = localStorage.getItem(pricesKey(accountId));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed as Record<string, string> : {};
  } catch {
    return {};
  }
};

const readNames = (accountId: string): Record<string, string> => {
  try {
    const raw = localStorage.getItem(namesKey(accountId));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed as Record<string, string> : {};
  } catch {
    return {};
  }
};

/** 手动改过的颜色名（原词 → 新名），按账号存本机 */
const readColorNames = (accountId: string): Record<string, string> => {
  try {
    const raw = localStorage.getItem(colorNamesKey(accountId));
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed as Record<string, string> : {};
  } catch {
    return {};
  }
};

const readChosen = (accountId: string): string[] => {
  try {
    const raw = localStorage.getItem(productsKey(accountId));
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
};

/** 颜色 → 「橙37*1 39*1 …」逐行文本；names 是手改过的颜色名（原词 → 新名） */
const colorLines = (colors: StatsColor[], names: Record<string, string> = {}): string[] =>
  colors.map((item) =>
    `${names[item.color] || item.color}${item.sizes.map((s) => `${s.size}*${s.count}`).join(" ")}`);

export function StatsPanel({
  accountId,
  accountsLabel = "",
}: {
  accountId: string | null;
  accountsLabel?: string;
}) {
  const [products, setProducts] = useState<ProductRow[]>([]);
  const [productsLoading, setProductsLoading] = useState(false);
  const [chosen, setChosen] = useState<string[]>([]);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerPicked, setPickerPicked] = useState<Set<string>>(new Set());
  const [stats, setStats] = useState<StatsResponse | null>(null);
  const [statsLoading, setStatsLoading] = useState(false);
  const [userId, setUserId] = useState("");
  const [tagging, setTagging] = useState(false);
  const [frozen, setFrozen] = useState<FrozenStat | null>(null);
  const [history, setHistory] = useState<HistoryRow[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyFrom, setHistoryFrom] = useState("");
  const [historyTo, setHistoryTo] = useState("");
  const [historyOpenKey, setHistoryOpenKey] = useState<string | null>(null);
  const [purchaseOpen, setPurchaseOpen] = useState(false);
  const [purchaseTime, setPurchaseTime] = useState("");
  const [names, setNames] = useState<Record<string, string>>({});
  const [prices, setPrices] = useState<Record<string, string>>({});
  const [snapshots, setSnapshots] = useState<Record<string, { title: string; picUrl: string; code: string }>>({});
  const [editingNameId, setEditingNameId] = useState<string | null>(null);
  const [nameDraft, setNameDraft] = useState("");
  const [colorNames, setColorNames] = useState<Record<string, string>>({});
  const [editingColor, setEditingColor] = useState<string | null>(null);
  const [colorDraft, setColorDraft] = useState("");

  // 换账号：读回这个账号上次选的产品和货代id
  useEffect(() => {
    if (!accountId) {
      setChosen([]);
      setStats(null);
      setUserId("");
      setNames({});
      setColorNames({});
      setEditingColor(null);
      return;
    }
    setChosen(readChosen(accountId));
    setStats(null);
    setNames(readNames(accountId));
    setPrices(readPrices(accountId));
    setSnapshots(readCardSnaps(accountId));
    setFrozen(readFrozen(accountId));
    setEditingNameId(null);
    setColorNames(readColorNames(accountId));
    setEditingColor(null);
    setUserId(localStorage.getItem(userIdKey(accountId)) ?? "");
  }, [accountId]);

  const changeUserId = (value: string): void => {
    const clean = value.replace(/\D/g, "").slice(0, 6);
    setUserId(clean);
    if (accountId) localStorage.setItem(userIdKey(accountId), clean);
  };

  const loadHistory = useCallback(async (): Promise<void> => {
    if (!accountId) {
      setHistory([]);
      return;
    }
    const cacheKey = `stats:history:${accountId}`;
    const cached = cacheGet<HistoryRow[]>(cacheKey);
    if (cached) setHistory(cached);
    try {
      const data = await api.get<{ history: HistoryRow[] }>("/purchase/stats/history", {
        query: { accountId },
      });
      cacheSet(cacheKey, data.history ?? []);
      setHistory(data.history ?? []);
    } catch {
      /* 历史读不出来不影响统计 */
    }
  }, [accountId]);

  useEffect(() => { void loadHistory(); }, [loadHistory]);

  const loadProducts = useCallback(async (): Promise<void> => {
    if (!accountId) {
      setProducts([]);
      return;
    }
    const cacheKey = `stats:products:${accountId}`;
    const cached = cacheGet<ProductRow[]>(cacheKey);
    if (cached) setProducts(cached);
    setProductsLoading(!cached);
    try {
      const data = await api.get<{ products: ProductRow[] }>("/purchase/stats/products", {
        query: { accountId },
        timeoutMs: 180_000,
      });
      const list = data.products ?? [];
      cacheSet(cacheKey, list);
      setProducts(list);
    } catch (caught) {
      if (!cached) {
        toast.error("加载产品失败", { description: apiErrorMessage(caught) });
        setProducts([]);
      }
    } finally {
      setProductsLoading(false);
    }
  }, [accountId]);

  useEffect(() => { void loadProducts(); }, [loadProducts]);

  const pickedKey = chosen.join(",");

  // 选中的产品变化 → 重新统计（只统计勾上的）
  useEffect(() => {
    if (!accountId || !pickedKey) {
      setStats(null);
      return;
    }
    let cancelled = false;
    const cacheKey = `stats:result:${accountId}|${pickedKey}`;
    const cached = cacheGet<StatsResponse>(cacheKey);
    if (cached) setStats(cached);
    setStatsLoading(!cached);
    void api
      .get<StatsResponse>("/purchase/stats", {
        query: { accountId, platformItemIds: pickedKey },
        timeoutMs: 180_000,
      })
      .then((data) => {
        if (cancelled) return;
        cacheSet(cacheKey, data);
        setStats(data);
      })
      .catch((caught) => {
        if (!cancelled) toast.error("统计失败", { description: apiErrorMessage(caught) });
      })
      .finally(() => { if (!cancelled) setStatsLoading(false); });
    return () => { cancelled = true; };
  }, [accountId, pickedKey]);

  const openPicker = (): void => {
    setPickerPicked(new Set(chosen));
    if (products.length === 0) void loadProducts();
    setPickerOpen(true);
  };

  const saveChosen = (next: string[]): void => {
    setChosen(next);
    if (accountId) localStorage.setItem(productsKey(accountId), JSON.stringify(next));
  };

  const confirmPicker = (): void => {
    saveChosen([...pickerPicked]);
    setPickerOpen(false);
  };

  const removeChosen = (id: string): void => {
    saveChosen(chosen.filter((item) => item !== id));
  };

  // 选中的产品卡片：产品今天没出单（不在当前订单列表里）也照样显示，用快照兜底
  const cards = useMemo(
    () => chosen
      .map((id) => {
        const live = products.find((product) => product.platformItemId === id);
        if (live) return live;
        const snap = snapshots[id];
        if (!snap) return null;
        return {
          platformItemId: id,
          title: snap.title,
          picUrl: snap.picUrl,
          code: snap.code,
          price: 0,
          currency: "",
          quantity: 0,
          colors: [],
        } as ProductRow;
      })
      .filter((product): product is ProductRow => Boolean(product)),
    [chosen, products, snapshots],
  );

  // 产品列表刷新时，把选中的那几个的名字/图片存下来（明天没出单也能显示卡片）
  useEffect(() => {
    if (!accountId || products.length === 0) return;
    setSnapshots((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const id of chosen) {
        const product = products.find((item) => item.platformItemId === id);
        if (!product) continue;
        const snap = { title: product.title, picUrl: product.picUrl, code: product.code };
        const old = prev[id];
        if (!old || old.title !== snap.title || old.picUrl !== snap.picUrl || old.code !== snap.code) {
          next[id] = snap;
          changed = true;
        }
      }
      if (!changed) return prev;
      try {
        localStorage.setItem(cardsKey(accountId), JSON.stringify(next));
      } catch {
        /* 存不进去不影响使用 */
      }
      return next;
    });
  }, [products, chosen, accountId]);

  const displayName = (product: ProductRow): string =>
    (names[product.platformItemId] || product.code || "").trim();

  const beginEditName = (product: ProductRow): void => {
    setEditingNameId(product.platformItemId);
    setNameDraft(displayName(product));
  };

  const commitName = (productId: string): void => {
    const next = { ...names };
    const value = nameDraft.trim();
    if (value) next[productId] = value;
    else delete next[productId];
    setNames(next);
    if (accountId) localStorage.setItem(namesKey(accountId), JSON.stringify(next));
    setEditingNameId(null);
  };

  const beginEditColor = (color: string): void => {
    setEditingColor(color);
    setColorDraft(colorNames[color] || color);
  };

  const commitColor = (color: string): void => {
    const value = colorDraft.trim();
    const next = { ...colorNames };
    if (value && value !== color) next[color] = value;
    else delete next[color];
    setColorNames(next);
    if (accountId) localStorage.setItem(colorNamesKey(accountId), JSON.stringify(next));
    setEditingColor(null);
  };

  const updatePrice = (productId: string, value: string): void => {
    const clean = value.replace(/[^0-9.]/g, "");
    const next = { ...prices };
    if (clean) next[productId] = clean;
    else delete next[productId];
    setPrices(next);
    if (accountId) localStorage.setItem(pricesKey(accountId), JSON.stringify(next));
  };

  const productForStyle = (style: StatsStyle): ProductRow | undefined =>
    (style.code ? cards.find((item) => item.code === style.code) : undefined)
    ?? cards.find((item) => item.title === style.title);

  const priceForStyle = (style: StatsStyle): number => {
    const product = productForStyle(style);
    const value = product ? Number(prices[product.platformItemId] ?? "") : NaN;
    return Number.isFinite(value) ? value : 0;
  };

  // 今天打过标签 → 显示固定为打标签那一刻的快照，后面再出新订单也不变
  const frozenActive = frozen && frozen.day === todayText() ? frozen : null;
  const shownStats = frozenActive ? frozenActive.stats : stats;

  const amountOf = (target: StatsResponse | null): number =>
    target ? target.styles.reduce((sum, style) => sum + style.total * priceForStyle(style), 0) : 0;
  const purchaseAmount = amountOf(shownStats);

  const historyShown = history.filter((row) => {
    const day = row.at.slice(0, 10);
    if (historyFrom && day < historyFrom) return false;
    if (historyTo && day > historyTo) return false;
    return true;
  });

  const nameForStyle = (style: StatsStyle): string => {
    // 同名款会合并：优先按款号找，找不到再按标题找
    const product = (style.code
      ? cards.find((item) => item.code === style.code)
      : undefined) ?? cards.find((item) => item.title === style.title);
    const custom = product ? names[product.platformItemId] : "";
    return (custom || style.code || product?.code || "—").trim() || "—";
  };

  const stampNow = (): string => todayText();

  /** 打标签 / 重打标签：打完把这一刻的统计冻住，后面新出的单不再自动加进来 */
  const tagStats = async (retag: boolean): Promise<void> => {
    if (!accountId || !pickedKey) return;
    setTagging(true);
    try {
      let target: StatsResponse | null = stats;
      if (retag) {
        // 重打标签：绕过缓存拉最新订单（含刚出的新单），再打
        target = await api.get<StatsResponse>("/purchase/stats", {
          query: { accountId, platformItemIds: pickedKey, refresh: true },
          timeoutMs: 180_000,
        });
        cacheSet(`stats:result:${accountId}|${pickedKey}`, target);
        setStats(target);
      }
      if (!target || (target.packages?.length ?? 0) === 0) {
        toast.info("没有可统计的订单");
        return;
      }
      const data = await api.post<{ day: string; tagged: number; noted: number }>(
        "/purchase/stats/tag",
        {
          packages: target.packages,
          accountId,
          total: target.total,
          amount: amountOf(target),
          userId,
          styles: target.styles.map((style) => ({
            name: nameForStyle(style),
            code: style.code,
            total: style.total,
            colors: style.colors,
          })),
        },
      );
      const snapshot: FrozenStat = { day: data.day, at: stampNow(), stats: target };
      setFrozen(snapshot);
      localStorage.setItem(frozenKey(accountId), JSON.stringify(snapshot));
      toast.success(
        `${retag ? "已重打标签" : "已打标签"} ${data.day.slice(5)}（${data.tagged} 个包裹，妙手备注 ${data.noted} 个）`,
      );
      void loadHistory();
    } catch (caught) {
      toast.error("打标签失败", { description: apiErrorMessage(caught) });
    } finally {
      setTagging(false);
    }
  };

  const styleText = (style: StatsStyle): string => {
    const lines: string[] = [];
    const heading = nameForStyle(style);
    if (heading && heading !== "—") lines.push(heading);
    lines.push(...colorLines(style.colors, colorNames));
    lines.push(userId ? `${style.total}双 ${userId}` : `${style.total}双`);
    return lines.join("\n");
  };

  /** 一个款式 → 白底图片的行（款号、颜色尺码、合计+货代id） */
  const styleLines = (style: StatsStyle): ImageLine[] => {
    const lines: ImageLine[] = [];
    const heading = nameForStyle(style);
    if (heading && heading !== "—") lines.push({ text: heading, size: 22 });
    colorLines(style.colors, colorNames).forEach((text, index) => {
      lines.push({ text, size: 20, gapBefore: index === 0 && lines.length > 0 ? 16 : 0 });
    });
    lines.push({
      text: userId ? `${style.total}双 ${userId}` : `${style.total}双`,
      size: 20,
      gapBefore: 16,
    });
    return lines;
  };

  const copyStyle = async (style: StatsStyle): Promise<void> => {
    const heading = nameForStyle(style);
    try {
      const blob = await renderTextImage(styleLines(style));
      await copyImageToClipboard(blob);
      toast.success(heading !== "—" ? `已复制图片 ${heading}` : "已复制图片");
    } catch {
      try {
        await navigator.clipboard.writeText(styleText(style));
        toast.success("剪贴板不支持图片，已复制文本");
      } catch {
        toast.error("复制失败");
      }
    }
  };

  const copyPurchaseImage = async (): Promise<void> => {
    if (!shownStats) return;
    const lines: ImageLine[] = [
      { text: "采购单", size: 26, bold: true },
      { text: purchaseTime, size: 18, muted: true },
      {
        text: `名字：${accountsLabel || "—"}${userId ? ` ${userId}` : ""}`,
        size: 20,
        gapBefore: 14,
      },
      { text: `总采购金额：￥${purchaseAmount > 0 ? purchaseAmount.toFixed(2) : "—"}`, size: 20 },
      { text: `合计：${shownStats.total}双`, size: 20 },
    ];
    for (const style of shownStats.styles) {
      lines.push({ text: `${nameForStyle(style)}  ${style.total}双`, size: 22, gapBefore: 22 });
      colorLines(style.colors, colorNames).forEach((text) => lines.push({ text, size: 20 }));
    }
    try {
      const blob = await renderTextImage(lines);
      await copyImageToClipboard(blob);
      toast.success("采购单图片已复制");
    } catch {
      toast.error("复制图片失败");
    }
  };

  return (
    <div className="flex flex-col gap-3">
      {/* 上半部分：产品选择 */}
      <section
        className="flex min-h-0 min-w-0 flex-col overflow-hidden rounded-lg border border-border bg-surface shadow-1"
        aria-label="产品选择"
      >
        <div className="flex h-10 shrink-0 items-center gap-2 border-b border-border-subtle px-3">
          <span className="truncate text-[13px] font-medium leading-5 text-fg">产品选择</span>
        </div>

        <div className="min-h-0 min-w-0 flex-1">
          {!accountId ? (
            <EmptyState
              title="先勾选账号"
              description="右上角账号下拉里勾上要统计哪个账号的订单。"
              minHeight={200}
            />
          ) : productsLoading ? (
            <div className="p-3"><SkeletonRows rows={3} /></div>
          ) : (
            <ul className="flex min-w-0 items-start gap-2.5 overflow-x-auto p-2.5 pb-2">
              {cards.map((product) => (
                <li key={product.platformItemId} className="w-[160px] shrink-0">
                  <div className="relative overflow-hidden rounded-md border border-brand-600 bg-surface ring-2 ring-brand-600/24">
                    {editingNameId === product.platformItemId ? (
                      <input
                        autoFocus
                        value={nameDraft}
                        maxLength={24}
                        placeholder="名字"
                        aria-label="产品名字"
                        onChange={(event) => setNameDraft(event.currentTarget.value)}
                        onBlur={() => commitName(product.platformItemId)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter") commitName(product.platformItemId);
                          if (event.key === "Escape") setEditingNameId(null);
                        }}
                        style={{
                          width: Math.min(190, Math.max(52, Math.ceil(measureTextWidth(nameDraft || "名字", 11)) + 22)),
                        }}
                        className="absolute left-1.5 top-1.5 z-[2] h-6 rounded-sm border border-brand-600 bg-surface px-1.5 text-[11px] text-fg outline-none"
                      />
                    ) : (
                      <button
                        type="button"
                        title="点击改名字"
                        onClick={() => beginEditName(product)}
                        className="absolute left-1.5 top-1.5 z-[1] max-w-[70%] truncate rounded-sm bg-overlay px-1.5 py-0.5 text-[11px] leading-4 text-white transition-opacity duration-fast hover:opacity-85"
                      >
                        {displayName(product) || "—"}
                      </button>
                    )}
                    <span className="absolute left-1.5 top-8 z-[1] flex items-center rounded-sm bg-overlay py-0.5 pl-1 pr-1 text-[11px] leading-4 text-white">
                      ￥
                      <input
                        value={prices[product.platformItemId] ?? ""}
                        inputMode="decimal"
                        aria-label="采购价"
                        onChange={(event) => updatePrice(product.platformItemId, event.currentTarget.value)}
                        style={{
                          width: Math.max(12, Math.ceil(measureTextWidth(prices[product.platformItemId] ?? "", 11)) + 1),
                        }}
                        className="bg-transparent pl-0.5 text-[11px] leading-4 text-white outline-none"
                      />
                    </span>
                    <button
                      type="button"
                      aria-label={`移除 ${product.title || product.platformItemId}`}
                      title="移除"
                      onClick={() => removeChosen(product.platformItemId)}
                      className="absolute right-1.5 top-1.5 z-[1] flex size-5 items-center justify-center rounded-full bg-overlay text-white transition-opacity duration-fast hover:opacity-85"
                    >
                      <X className="size-3" strokeWidth={2} />
                    </button>
                    <span className="block aspect-square w-full overflow-hidden bg-canvas-inset">
                      <RemoteImage src={product.picUrl} alt={product.title} />
                    </span>
                  </div>
                </li>
              ))}
              <li className="w-[160px] shrink-0">
                <button
                  type="button"
                  aria-label="选择产品"
                  title="选择产品"
                  onClick={openPicker}
                  className="flex aspect-square w-full items-center justify-center rounded-md border border-border bg-surface text-fg-muted transition-colors duration-fast hover:border-border-strong hover:text-fg"
                >
                  <Plus className="size-7" strokeWidth={1.25} />
                </button>
              </li>
            </ul>
          )}
        </div>
      </section>

      {/* 下半部分：统计数据 */}
      {chosen.length > 0 ? (
        <section
          className="flex min-w-0 flex-col overflow-hidden rounded-lg border border-border bg-surface shadow-1"
          aria-label="统计数据"
        >
          <div className="flex h-10 shrink-0 items-center gap-2 border-b border-border-subtle px-3">
            <span className="text-[13px] font-medium leading-5 text-fg">统计数据</span>
            <span className="rounded-md bg-brand-50 px-2 py-0.5 text-[13px] font-semibold leading-5 text-brand-700">
              {shownStats?.total ?? 0}双 / ￥{purchaseAmount > 0 ? Math.round(purchaseAmount) : "—"}
            </span>
            <Input
              value={userId}
              inputMode="numeric"
              maxLength={6}
              placeholder="货代id"
              aria-label="货代id"
              onChange={(event) => changeUserId(event.currentTarget.value)}
              className="h-7 w-[96px] px-2 text-center font-mono text-[13px]"
            />
            <div className="ml-auto flex items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                loading={tagging}
                loadingText={frozenActive ? "重打标签" : "打标签"}
                disabled={!shownStats || (shownStats.packages?.length ?? 0) === 0}
                onClick={() => void tagStats(Boolean(frozenActive))}
              >
                {frozenActive ? "重打标签" : "打标签"}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                disabled={!shownStats}
                onClick={() => { setPurchaseTime(stampNow()); setPurchaseOpen(true); }}
              >
                采购单
              </Button>
              <Button
                size="sm"
                variant="secondary"
                icon={<History className="size-3.5" />}
                onClick={() => { setHistoryOpen(true); void loadHistory(); }}
              >
                统计历史
              </Button>
            </div>
          </div>

          {statsLoading && !shownStats ? (
            <div className="p-3">
              <SkeletonRows rows={3} />
            </div>
          ) : shownStats && shownStats.styles.length > 0 ? (
            <div className="grid gap-3 p-3 [grid-template-columns:repeat(3,minmax(0,1fr))]">
              {shownStats.styles.map((style) => (
                <div
                  key={style.title}
                  className="flex min-w-0 flex-col rounded-md border border-border bg-surface p-3"
                >
                  <div className="flex items-center gap-2">
                    <span className="truncate text-[13px] font-medium leading-5 text-fg">
                      {nameForStyle(style)}
                    </span>
                    <Button
                      size="sm"
                      variant="secondary"
                      className="ml-auto shrink-0"
                      icon={<Copy className="size-3.5" />}
                      onClick={() => void copyStyle(style)}
                    >
                      复制
                    </Button>
                  </div>
                  <div className="mt-1 flex flex-col font-sans text-[13px] leading-6 text-fg">
                    {style.colors.map((item) => (
                      <div key={item.color} className="flex min-w-0 items-baseline">
                        {editingColor === item.color ? (
                          <input
                            autoFocus
                            value={colorDraft}
                            maxLength={16}
                            placeholder="颜色名"
                            aria-label={`改颜色名 ${item.color}`}
                            onChange={(event) => setColorDraft(event.currentTarget.value)}
                            onBlur={() => commitColor(item.color)}
                            onKeyDown={(event) => {
                              if (event.key === "Enter") commitColor(item.color);
                              if (event.key === "Escape") setEditingColor(null);
                            }}
                            style={{
                              width: Math.min(
                                160,
                                Math.max(40, Math.ceil(measureTextWidth(colorDraft || "颜色", 13)) + 18),
                              ),
                            }}
                            className="h-6 shrink-0 rounded-sm border border-brand-600 bg-surface px-1 text-[13px] leading-5 text-fg outline-none"
                          />
                        ) : (
                          <button
                            type="button"
                            title="点击改颜色名"
                            onClick={() => beginEditColor(item.color)}
                            className="shrink-0 rounded-sm border border-transparent px-0.5 text-left text-fg transition-colors duration-fast hover:border-border-strong hover:bg-canvas-inset"
                          >
                            {colorNames[item.color] || item.color}
                          </button>
                        )}
                        <span className="min-w-0 break-words">
                          {item.sizes.map((s) => `${s.size}*${s.count}`).join(" ")}
                        </span>
                      </div>
                    ))}
                    <span>
                      {userId ? `${style.total}双 ${userId}` : `${style.total}双`}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="px-3 py-4 text-[13px] text-fg-secondary">没有可统计的商品</p>
          )}
        </section>
      ) : null}

      {/* 选择产品弹窗 */}
      <Dialog
        open={pickerOpen}
        onOpenChange={(open) => setPickerOpen(open)}
        title="选择产品"
        size="lg"
        closeOnOverlay={false}
        footer={(
          <>
            <Button variant="secondary" onClick={() => setPickerOpen(false)}>取消</Button>
            <Button variant="primary" onClick={confirmPicker}>确定</Button>
          </>
        )}
      >
        {products.length === 0 ? (
          <EmptyState
            title="订单里没有鞋子"
            description="这个账号待处理的订单里没有商品。"
            minHeight={140}
          />
        ) : (
          <ul
            className="grid max-h-[420px] min-w-0 content-start gap-2.5 overflow-y-auto
                       [grid-template-columns:repeat(auto-fill,minmax(clamp(110px,24%,160px),1fr))]"
          >
            {products.map((product) => {
              const checked = pickerPicked.has(product.platformItemId);
              return (
                <li key={product.platformItemId}>
                  <div
                    className={cn(
                      "relative overflow-hidden rounded-md border bg-surface",
                      checked
                        ? "border-brand-600 ring-2 ring-brand-600/24"
                        : "border-border hover:border-border-strong",
                    )}
                  >
                    <span className="absolute right-2 top-2 z-[1]">
                      <Checkbox
                        checked={checked}
                        aria-label={`选择 ${product.title || product.platformItemId}`}
                        onChange={(next) => {
                          setPickerPicked((prev) => {
                            const set = new Set(prev);
                            if (next) set.add(product.platformItemId);
                            else set.delete(product.platformItemId);
                            return set;
                          });
                        }}
                      />
                    </span>
                    <span className="block aspect-square w-full overflow-hidden bg-canvas-inset">
                      <RemoteImage src={product.picUrl} alt={product.title} />
                    </span>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </Dialog>

      {/* 采购单弹窗 */}
      <Dialog
        open={purchaseOpen}
        onOpenChange={(open) => setPurchaseOpen(open)}
        title="采购单"
        size="lg"
        footer={(
          <Button
            variant="secondary"
            icon={<Copy className="size-3.5" />}
            disabled={!shownStats}
            onClick={() => void copyPurchaseImage()}
          >
            复制图片
          </Button>
        )}
      >
        {shownStats ? (
          <div className="overflow-hidden rounded-lg border border-border bg-surface text-[13px] leading-5">
            <div className="flex items-start justify-between gap-4 border-b border-border px-4 py-3">
              <div>
                <p className="font-medium text-fg">
                  {accountsLabel || "—"}{userId ? ` ${userId}` : ""}
                </p>
                <p className="mt-0.5 text-xs text-fg-muted">
                  {purchaseTime} · 合计 {shownStats.total}双
                </p>
              </div>
              <div className="text-right">
                <p className="text-xs text-fg-muted">总采购金额</p>
                <p className="text-[17px] font-semibold leading-6 text-fg">
                  ￥{purchaseAmount > 0 ? purchaseAmount.toFixed(2) : "—"}
                </p>
              </div>
            </div>

            <ul className="divide-y divide-border-subtle">
              {shownStats.styles.map((style) => (
                <li key={style.title} className="px-4 py-2.5">
                  <p className="font-medium text-fg">
                    {nameForStyle(style)} · {style.total}双
                  </p>
                  <pre className="mt-1 whitespace-pre-wrap break-words font-sans text-fg-secondary">
                    {colorLines(style.colors, colorNames).join("\n")}
                  </pre>
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="text-[13px] leading-5 text-fg-secondary">暂无数据</p>
        )}
      </Dialog>

      {/* 统计历史弹窗 */}
      <Dialog
        open={historyOpen}
        onOpenChange={(open) => setHistoryOpen(open)}
        title="统计历史"
        size="lg"
      >
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <span className="text-xs text-fg-muted">时间</span>
          <input
            type="date"
            value={historyFrom}
            aria-label="开始日期"
            onChange={(event) => setHistoryFrom(event.currentTarget.value)}
            className="h-7 rounded-sm border border-border bg-surface px-2 text-xs text-fg outline-none focus-visible:ring-2 focus-visible:ring-brand-400"
          />
          <span className="text-xs text-fg-muted">至</span>
          <input
            type="date"
            value={historyTo}
            aria-label="结束日期"
            onChange={(event) => setHistoryTo(event.currentTarget.value)}
            className="h-7 rounded-sm border border-border bg-surface px-2 text-xs text-fg outline-none focus-visible:ring-2 focus-visible:ring-brand-400"
          />
          {historyFrom || historyTo ? (
            <button
              type="button"
              onClick={() => { setHistoryFrom(""); setHistoryTo(""); }}
              className="rounded-sm px-1.5 py-0.5 text-xs text-fg-muted transition-colors duration-fast hover:bg-canvas-inset"
            >
              清空
            </button>
          ) : null}
        </div>

        {historyShown.length === 0 ? (
          <p className="text-[13px] text-fg-secondary">暂无记录</p>
        ) : (
          <ul className="max-h-[480px] space-y-2 overflow-y-auto pr-1">
            {historyShown.map((row, index) => {
              const key = `${row.at}-${index}`;
              const expanded = historyOpenKey === key;
              return (
                <li key={key} className="rounded-md border border-border bg-surface">
                  <button
                    type="button"
                    aria-expanded={expanded}
                    onClick={() => setHistoryOpenKey(expanded ? null : key)}
                    className="flex w-full flex-wrap items-center gap-2 px-3 py-2 text-left text-[13px] leading-5 transition-colors duration-fast hover:bg-canvas-inset"
                  >
                    <span className="font-mono text-xs text-fg-muted">{row.at.slice(5, 16)}</span>
                    <span className="font-medium text-fg">{row.accountName || row.accountId || "—"}</span>
                    <span className="rounded-md bg-brand-50 px-1.5 py-0.5 text-xs font-medium text-brand-700">
                      {row.total}双
                    </span>
                    {row.amount ? (
                      <span className="text-xs font-medium text-fg-secondary">￥{row.amount.toFixed(2)}</span>
                    ) : null}
                    <span className="text-xs text-fg-muted">{row.packages} 个包裹</span>
                    {userId || row.userId ? (
                      <span className="text-xs text-fg-muted">货代id {userId || row.userId}</span>
                    ) : null}
                    <ChevronDown
                      className={cn(
                        "ml-auto size-3.5 shrink-0 text-fg-muted transition-transform duration-fast",
                        expanded && "rotate-180",
                      )}
                    />
                  </button>
                  {expanded && row.styles.length > 0 ? (
                    <div className="grid gap-2 border-t border-border-subtle p-3 [grid-template-columns:repeat(3,minmax(0,1fr))]">
                      {row.styles.map((style, styleIndex) => (
                        <div key={`${style.name}-${styleIndex}`} className="rounded-sm bg-canvas-inset p-2">
                          <p className="text-[13px] font-medium leading-5 text-fg">{style.name || "—"}</p>
                          <pre className="mt-0.5 whitespace-pre-wrap break-words font-sans text-xs leading-5 text-fg-secondary">
                            {colorLines(style.colors, colorNames).join("\n")}
                            {"\n"}
                            {style.total}双
                          </pre>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
      </Dialog>
    </div>
  );
}

export default StatsPanel;
