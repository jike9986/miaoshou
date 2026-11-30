// architecture §4.6 前端状态分层 —— 界面状态（Zustand）
// 只放「不进服务端」的状态：筛选、分页、选中集合、抽屉/弹窗开关。
// 服务端状态一律走 TanStack Query（@/lib/queries），两边不重复。

import { create } from "zustand";
import type {
  ProductSort,
  ProductStatus,
  QualityReviewStatus,
  ScheduleFrequency,
  WordCategory,
} from "@/lib/types";

/* ================================================================== *
 * 会话级：当前店铺（顶部店铺下拉，跨页面共享）
 * ================================================================== */

const CURRENT_SHOP_STORAGE_KEY = "aohuang.session.current-shop.v1";
const OPERATOR_ID_STORAGE_KEY = "aohuang.operator.id";

// 存档格式：`<accountId>:<shopId>`。
//
// 为什么必须带 accountId（2026-11-30 修「点过别人的店，切账号后默认认领
// 到别人店里」）：shopId 只在妙手账号内唯一，两个账号可以有同号店铺，更常见
// 的情况是选定店铺属于 A 账号，切到 B 账号后这一行仍被读出来 —— 顶部下拉
// 显示 B 的店铺列表，但 currentShopId 还是 A 的，认领直接写进 A 的店。
//
// 老存档（只有 shopId、没有冒号）在读取时一律丢弃：无法判断它属于哪个账号，
// 保守做法是当作「未选」，由界面回落到当前账号的第一家店铺。
const SHOP_SCOPE_SEPARATOR = ":";

function currentShopStorageKey(): string | null {
  let operatorId: string | null = null;
  try {
    operatorId = typeof window === "undefined"
      ? null
      : window.localStorage.getItem(OPERATOR_ID_STORAGE_KEY);
  } catch {
    return null;
  }
  return operatorId ? `${CURRENT_SHOP_STORAGE_KEY}.${encodeURIComponent(operatorId)}` : null;
}

function readCurrentOperatorShop(accountId: string | null = null): string | null {
  const key = currentShopStorageKey();
  if (!key || typeof window === "undefined") return null;
  let raw: string | null = null;
  try {
    raw = window.localStorage.getItem(key);
  } catch {
    return null;
  }
  if (!raw) return null;
  const at = raw.indexOf(SHOP_SCOPE_SEPARATOR);
  // 老格式（无 accountId）不再信任：清除掉，让调用方按当前账号重选。
  if (at <= 0) {
    try {
      window.localStorage.removeItem(key);
    } catch {
      // 清不掉也不影响本次判断。
    }
    return null;
  }
  const savedAccountId = raw.slice(0, at);
  const savedShopId = raw.slice(at + 1);
  if (!savedShopId) return null;
  // 没有账号上下文时不返回任何店铺，避免「不知道是谁的店铺」被当成有效选择。
  if (!accountId || savedAccountId !== accountId) return null;
  return savedShopId;
}

function persistCurrentOperatorShop(shopId: string | null, accountId: string | null): void {
  const key = currentShopStorageKey();
  if (!key || typeof window === "undefined") return;
  try {
    if (shopId && accountId) {
      window.localStorage.setItem(
        key, `${accountId}${SHOP_SCOPE_SEPARATOR}${shopId}`);
    } else {
      window.localStorage.removeItem(key);
    }
  } catch {
    // 店铺选择写入失败不应阻断当前页面操作。
  }
}

export interface SessionState {
  /** 顶部下拉选中的店铺 id；null 表示未选 */
  currentShopId: string | null;
  /** 这个店铺属于哪个妙手账号（与 currentShopId 成对，缺一不可） */
  currentShopAccountId: string | null;
  /**
   * 选定店铺。accountId 必传 —— 只给 shopId 无法判断归属，
   * 传 null 等于「清空选择」。
   */
  setCurrentShop: (shopId: string | null, accountId: string | null) => void;
  /** 兼容旧调用点：不带账号时视为清空，防止再次出现无归属的店铺选择 */
  setCurrentShopId: (shopId: string | null) => void;
  /** 账号切换后重新读存档：只有存档里记的账号与传入一致才会恢复店铺 */
  syncCurrentShopFromStorage: (accountId: string | null) => void;
}

function readScopedShop(): { shopId: string | null; accountId: string | null } {
  const rawKey = currentShopStorageKey();
  if (!rawKey || typeof window === "undefined") {
    return { shopId: null, accountId: null };
  }
  let raw: string | null = null;
  try {
    raw = window.localStorage.getItem(rawKey);
  } catch {
    return { shopId: null, accountId: null };
  }
  const at = (raw ?? "").indexOf(SHOP_SCOPE_SEPARATOR);
  const accountId = at > 0 ? String(raw).slice(0, at) : null;
  const shopId = readCurrentOperatorShop(accountId);
  return shopId ? { shopId, accountId } : { shopId: null, accountId: null };
}

const initialScope = readScopedShop();

export const useSessionStore = create<SessionState>((set) => ({
  currentShopId: initialScope.shopId,
  currentShopAccountId: initialScope.accountId,
  setCurrentShop: (shopId, accountId) => {
    const nextShopId = shopId && accountId ? shopId : null;
    const nextAccountId = nextShopId ? accountId : null;
    persistCurrentOperatorShop(nextShopId, nextAccountId);
    set({ currentShopId: nextShopId, currentShopAccountId: nextAccountId });
  },
  setCurrentShopId: (shopId) => {
    // 迁移期兜底：没账号归属的写入无法持久化，只在内存里保留到下一次
    // setCurrentShop 覆盖它。这样旧代码不会再把脏 shopId 写进存档。
    set((state) => (shopId
      ? { currentShopId: shopId, currentShopAccountId: state.currentShopAccountId }
      : { currentShopId: null, currentShopAccountId: null }));
    if (!shopId) persistCurrentOperatorShop(null, null);
  },
  syncCurrentShopFromStorage: (accountId) => {
    const scoped = readScopedShop();
    const shopId = scoped.accountId && scoped.accountId === accountId
      ? scoped.shopId : null;
    set({
      currentShopId: shopId,
      currentShopAccountId: shopId ? accountId : null,
    });
  },
}));

/**
 * 业务页取「当前账号下的当前店铺」。
 *
 * 直接用 `currentShopId` 是不安全的：它的值可能是上一个账号选中的店，
 * 而页面上的 `accountId` 已经换了人。这里把两者绑在一起 —— 账号对不上
 * 就返回 null，调用方走「请先选择店铺」的分支，绝不可能把认领/发布
 * 静默落到别人的店里。
 */
export function useScopedShopId(accountId: string | null | undefined): string | null {
  const shopId = useSessionStore((state) => state.currentShopId);
  const shopAccountId = useSessionStore((state) => state.currentShopAccountId);
  if (!shopId || !accountId || shopAccountId !== accountId) return null;
  return shopId;
}

/* ================================================================== *
 * 成品仓库
 * ================================================================== */

export type WarehouseCategoryFilter =
  | { kind: "all" }
  | { kind: "cid"; cid: string; name: string }
  | { kind: "categoryId"; categoryId: string; name: string }
  | { kind: "group"; groupId: string; name: string };

export interface WarehouseState {
  page: number;
  pageSize: number;
  sort: ProductSort;
  /** 输入框里的原始值（300ms 后才进查询） */
  searchDraft: string;
  /** 已生效的搜索词 */
  q: string;
  claimed: boolean | null;
  status: ProductStatus | null;
  qualityStatus: QualityReviewStatus | null;
  /** 货源筛选：missing＝没有货源链接，present＝有。仅老师/管理员可用 */
  sourceStatus: "missing" | "present" | null;
  category: WarehouseCategoryFilter;
  /** 选中商品 id（跨页保留） */
  selected: string[];

  setPage: (page: number) => void;
  setPageSize: (pageSize: number) => void;
  setSort: (sort: ProductSort) => void;
  setSearchDraft: (value: string) => void;
  setQ: (value: string) => void;
  setClaimed: (claimed: boolean | null) => void;
  setStatus: (status: ProductStatus | null) => void;
  setQualityStatus: (status: QualityReviewStatus | null) => void;
  setSourceStatus: (status: "missing" | "present" | null) => void;
  setCategory: (category: WarehouseCategoryFilter) => void;
  toggleSelected: (id: string) => void;
  selectMany: (ids: string[]) => void;
  deselectMany: (ids: string[]) => void;
  clearSelected: () => void;
}

export const useWarehouseStore = create<WarehouseState>((set) => ({
  page: 1,
  pageSize: 20,
  sort: "savedDesc",
  searchDraft: "",
  q: "",
  claimed: null,
  status: null,
  qualityStatus: null,
  sourceStatus: null,
  category: { kind: "all" },
  selected: [],

  // 换页只改页码：选中集合跨页保留（批量操作对整批生效）
  setPage: (page) => set({ page }),
  // 换筛选条件必须清空选中：否则会对不可见商品执行批量改分类/删除
  setPageSize: (pageSize) => set({ pageSize, page: 1, selected: [] }),
  setSort: (sort) => set({ sort, page: 1, selected: [] }),
  setSearchDraft: (searchDraft) => set({ searchDraft }),
  setQ: (q) => set({ q, page: 1, selected: [] }),
  setClaimed: (claimed) => set({ claimed, page: 1, selected: [] }),
  setStatus: (status) => set({ status, page: 1, selected: [] }),
  setQualityStatus: (qualityStatus) => set({ qualityStatus, page: 1, selected: [] }),
  setSourceStatus: (sourceStatus) => set({ sourceStatus, page: 1, selected: [] }),
  setCategory: (category) => set({ category, page: 1, selected: [] }),
  toggleSelected: (id) =>
    set((state) => ({
      selected: state.selected.includes(id)
        ? state.selected.filter((item) => item !== id)
        : [...state.selected, id],
    })),
  selectMany: (ids) =>
    set((state) => {
      const merged = new Set([...state.selected, ...ids]);
      return { selected: Array.from(merged) };
    }),
  deselectMany: (ids) =>
    set((state) => {
      const removed = new Set(ids);
      return { selected: state.selected.filter((id) => !removed.has(id)) };
    }),
  clearSelected: () => set({ selected: [] }),
}));

/* ================================================================== *
 * 违规词库
 * ================================================================== */

export interface WordsState {
  page: number;
  /** 上限 500（api.md §10.1） */
  pageSize: number;
  category: WordCategory | null;
  searchDraft: string;
  q: string;
  selectedWords: string[];

  setPage: (page: number) => void;
  setPageSize: (pageSize: number) => void;
  setCategory: (category: WordCategory | null) => void;
  setSearchDraft: (value: string) => void;
  setQ: (value: string) => void;
  toggleWord: (word: string) => void;
  setWords: (words: string[]) => void;
  clearWords: () => void;
}

export const useWordsStore = create<WordsState>((set) => ({
  page: 1,
  pageSize: 100,
  category: null,
  searchDraft: "",
  q: "",
  selectedWords: [],

  setPage: (page) => set({ page }),
  setPageSize: (pageSize) => set({ pageSize, page: 1 }),
  setCategory: (category) => set({ category, page: 1, selectedWords: [] }),
  setSearchDraft: (searchDraft) => set({ searchDraft }),
  setQ: (q) => set({ q, page: 1 }),
  toggleWord: (word) =>
    set((state) => ({
      selectedWords: state.selectedWords.includes(word)
        ? state.selectedWords.filter((item) => item !== word)
        : [...state.selectedWords, word],
    })),
  setWords: (words) => set({ selectedWords: words }),
  clearWords: () => set({ selectedWords: [] }),
}));

/** Clear selections and shop context that must not carry across software users. */
export function resetOperatorSessionUiState(): void {
  // 清掉内存态的店铺选择；存档里的账号归属校验交给 syncCurrentShopFromStorage，
  // 由界面在拿到当前账号后调用 —— 这里不能凭空假设账号是谁。
  useSessionStore.setState({ currentShopId: null, currentShopAccountId: null });
  useWarehouseStore.setState({
    page: 1,
    pageSize: 20,
    sort: "savedDesc",
    searchDraft: "",
    q: "",
    claimed: null,
    status: null,
    qualityStatus: null,
    category: { kind: "all" },
    selected: [],
  });
  useWordsStore.setState({
    page: 1,
    pageSize: 100,
    category: null,
    searchDraft: "",
    q: "",
    selectedWords: [],
  });
  usePublishLogsStore.setState({ page: 1, pageSize: 20, status: null });
}

/* ================================================================== *
 * 发布记录
 * ================================================================== */

export interface PublishLogsState {
  page: number;
  pageSize: number;
  status: string | null;

  setPage: (page: number) => void;
  setPageSize: (pageSize: number) => void;
  setStatus: (status: string | null) => void;
}

export const usePublishLogsStore = create<PublishLogsState>((set) => ({
  page: 1,
  pageSize: 20,
  status: null,
  setPage: (page) => set({ page }),
  setPageSize: (pageSize) => set({ pageSize, page: 1 }),
  setStatus: (status) => set({ status, page: 1 }),
}));

/* ================================================================== *
 * 定时发布：表单默认值（新建时用到）
 * ================================================================== */

export interface ScheduleFormDraft {
  name: string;
  frequency: ScheduleFrequency;
  time: string;
  days: number[];
  dayOfMonth: number[];
  startDate: string;
  endDate: string;
  perRun: number;
  claimOnly: boolean;
}

function scheduleNowTime(): string {
  const now = new Date();
  const pad = (value: number): string => String(value).padStart(2, "0");
  return `${pad(now.getHours())}:${pad(now.getMinutes())}`;
}

export const EMPTY_SCHEDULE_FORM: ScheduleFormDraft = {
  name: "",
  frequency: "daily",
  time: scheduleNowTime(),
  days: [],
  dayOfMonth: [],
  startDate: "",
  endDate: "",
  perRun: 10,
  claimOnly: false,
};
