// features/automation —— 自动化上品（老版第一个板块，一屏布局重做）
//
// 版面（对齐老版 0.1.4，一屏内全部可见）：
//   ┌──────────────────────────────────────┬──────────────┐
//   │ 选择要处理的商品（单行工具栏 + 卡片网格）│ 处理状态      │
//   │ 处理设置（语言/四开关同行/七格数字/尺码图）│ 任务摘要      │
//   └──────────────────────────────────────┴──────────────┘
//   顶部工具条：账号切换 · 店铺切换 · 开始处理（右侧固定 320px 进度列）
//
// 连接妙手：左侧导航已有独立板块，本页不再重复放连接面板（老版也只是个折叠条）。
//
// 真实接口（全部复用 @/lib/queries + @/lib/api，不臆造）：
//   GET   /auth/status                     useAuthStatus（连接面板 + 连接态）
//   POST  /auth/connect                    useConnectAccount（连接 / 切账号）
//   PATCH /auth/accounts/{accountId}       改名（无 hook，直接 api.patch）
//   GET   /collect-box                     useCollectBoxList（选品列表，扫描即查询）
//   GET   /system/templates                useTemplates（定价模板名）
//   GET   /size-charts                     useSizeCharts（尺码图库）
//   DELETE/size-charts/{id}                useDeleteSizeChart
//   POST  /collect-box/{detailId}/process  useProcessCollectItem（真正跑一件）
//
// 明确不可用的能力（按钮禁用并给出 title 说明，不假装）：
//   · 上传尺码图 —— 后端只有「登记图床地址」的 POST /size-charts，没有文件上传接口
//   · 全结果批量选择 —— 后端 /collect-box 不支持一次返回全量选品，需逐页选择

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Pencil, Play, RefreshCw, Square, Tag } from "lucide-react";
import { api, apiErrorMessage, isApiError, resolveApiBase, resolveToken } from "@/lib/api";
import { formatCount, cn } from "@/lib/utils";
import { queryKeys } from "@/lib/queryKeys";
import { useIsNarrow, useMediaQuery } from "@/hooks/useMediaQuery";
import {
  useAuthStatus,
  useCollectBoxList,
  useAssignSiteItems,
  useProcessCollectItem,
  usePublish,
  useShops,
  useTemplates,
  useWorkflowDefaults,
  useSaveWorkflowDefaults,
  useCreateAutomationRun,
  useLatestAutomationRun,
  useRecoverAutomationRun,
  useStartAutomationRunItem,
  useAutomationRunProcessResult,
  useStartAutomationPublish,
  useResumeAutomationPublish,
  useRetryAutomationPublish,
  useAutomationPublishResult,
  useRefreshPublishLogs,
  useProductDetail,
} from "@/lib/queries";
import { useSizeCharts, pickCharts, pickDefaultUrl, buildDefaultSizeChart } from "@/features/automation/useSizeCharts";
import { PriceTemplateDialog } from "@/features/warehouse/PriceTemplateDialog";
import type { AutomationPublishConfirmation, AutomationRunRecord, CollectBoxItem } from "@/lib/types";
import { PageContent, PageHeader } from "@/components/layout";
import {
  Badge,
  Button,
  Card,
  CardTitle,
  Dialog,
  EmptyState,
  InlineError,
  SkeletonRows,
  toast,
} from "@/components/ui";
import { ProcessSettings } from "@/features/automation/ProcessSettings";
import {
  automationImagesPending, automationPublishOutcome, pendingAutomationPublishAction,
  retainAutomationSelection,
} from "@/features/automation/automationPublish";
import { ProductPicker } from "@/features/automation/ProductPicker";
import { isCollectBoxReadOnly } from "@/features/automation/collectBoxSelectionGate.mjs";
import { ProgressPanel } from "@/features/automation/ProgressPanel";
import { RunHistoryPanel } from "@/features/automation/RunHistoryPanel";
import { AccountSwitcher } from "@/features/auth/UnlockPage";
import { useScopedShopId } from "@/features/stores";
import { useOperatorIdentity } from "@/lib/operator";
import {
  DEFAULT_SETTINGS,
  IDLE_RUN,
  loadSettings,
  saveSettings,
  type AutomationSettings,
  type ItemStage,
  type ItemProgress,
  type ListFilter,
  type RunFailure,
  type RunState,
} from "@/features/automation/types";

/**
 * 用户手动点击「刷新」清空后，这个集合记下那个 run id。
 * 模块级变量：页面内切换 Tab 会卸载再挂载组件，但不会刷新页面，
 * 模块级变量在整个 SPA 生命周期内保持，能让 hydrateRun 知道
 * 「这条记录用户已经主动清掉，不要再自动恢复它」。
 * 同时持久化到 localStorage，确保重启软件后仍然有效。
 */
const RESET_IDS_KEY = "miaoshou:reset-run-ids";
function _loadResetIds(): Set<string> {
  try {
    const raw = localStorage.getItem(RESET_IDS_KEY);
    if (raw) return new Set(JSON.parse(raw) as string[]);
  } catch { /* ignore */ }
  return new Set<string>();
}
const userResetRunIds = _loadResetIds();
function markRunReset(id: string): void {
  userResetRunIds.add(id);
  try {
    const arr = Array.from(userResetRunIds).slice(-50); // 最多保留 50 条
    localStorage.setItem(RESET_IDS_KEY, JSON.stringify(arr));
  } catch { /* ignore */ }
}

/** 已勾选商品的快照：跨页勾选后仍能拿到 detailId / shopId 去处理 */
interface SelectionEntry {
  key: string;
  detailId: string;
  shopId: string;
  title: string;
  /** 公共采集箱明细 ID —— 货源链接的唯一来源，处理时要带进 process 请求 */
  commonCollectBoxDetailId?: string | null;
}

const MAX_RUN_ITEMS = 200;

const QUALITY_REASON_LABELS: Record<string, string> = {
  missing_weight: "缺少重量",
  missing_dimensions: "缺少包裹尺寸",
  default_dimensions: "包裹尺寸仍是默认值",
  unverified: "尚未人工核验",
  stale_review: "核验记录对应旧版本",
};

function measureLabel(value: unknown, unit: string): string {
  if (value === null || value === undefined || value === "") return "未填写";
  return `${String(value)} ${unit}`;
}

const DATE_FORMAT = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});

export function AutomationPage() {
  const queryClient = useQueryClient();
  const { data: status } = useAuthStatus();
  const operatorIdentity = useOperatorIdentity();
  const operatorId = operatorIdentity?.id ?? null;
  const canManageSharedAssets = operatorIdentity?.role === "teacher" || operatorIdentity?.role === "admin";
  const connected = status?.connected ?? false;
  // 店铺与账号必须配对：切账号后存档里别人的店会被判为无效（返回 null）。
  const currentShopId = useScopedShopId(status?.accountId ?? null);
  const narrow = useIsNarrow();
  const shortViewport = useMediaQuery("(max-height: 760px)");
  const scrollLayout = narrow || shortViewport;

  /* ---------------- 列表查询参数 ---------------- */
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [filter, setFilter] = useState<ListFilter>("all");

  const listQuery = useCollectBoxList(
    // status 必须传 "notPublished"：后端把 "all" 翻译成 upstream_status=None，
    // 等于让妙手不做发布状态过滤，已发布的老商品会被一起扫进来。
    // 用户打开妙手采集箱看到的是「未发布」那一条，两边必须对齐，
    // 否则就会出现「页面 20 条、实际 1 条」的错位。
    // 页面上的「全部/已勾选/待处理…」是本地筛选（ListFilter），不参与这个参数。
    { page, pageSize, status: "notPublished", accountId: status?.accountId ?? null },
    connected
  );

  const items = useMemo<CollectBoxItem[]>(() => listQuery.data?.items ?? [], [listQuery.data?.items]);
  const total = listQuery.data?.total ?? 0;
  const hasMore = listQuery.data?.hasMore ?? false;
  const listSelectionBusy = isCollectBoxReadOnly({
    loading: listQuery.isLoading,
    verified: listQuery.isFetchedAfterMount,
    placeholder: listQuery.isPlaceholderData,
    degraded: listQuery.data?.degraded ?? false,
    failed: listQuery.isError || listQuery.isRefetchError,
  });

  const refetchList = listQuery.refetchFresh;

  /* ---------------- 启动时自动分配店铺（2026-11-21）---------------- */
  //
  // 负责人要求：「打开这个软件如果有未分配的自动分配，在还没有开始自动化
  // 处理就把这些产品全部自动弄好」。
  //
  // 妙手采集箱有两种商品：已分配到店铺的（正常）和只采集到采集箱、还没
  // 分配店铺的（site 模式）。后者原来在列表里显示不出来，也没法处理。
  //
  // 现在：**软件打开、采集箱第一次加载完成后**，如果发现还有 site 商品，
  // 就主动调一次批量认领，把它们分到顶部选中的店铺。这样用户看到的采集箱
  // 永远是「全部可处理」的状态，不用等点了「开始自动化」才逐件认领。
  //
  // 三个约束：
  //   · 每次启动只跑**一次**（assignedRef）—— 用户手动刷新列表不该反复
  //     触发上游写操作，认领是不可撤销的
  //   · 只在有 site 商品时才发请求 —— 绝大多数情况下一件都没有，不该平白
  //     多一个网络请求
  //   · 失败静默 —— 这是启动期的后台动作，不该弹窗打断用户；
  //     失败了下次打开还会再试
  const assignedSiteRef = useRef(false);
  const assignSiteItems = useAssignSiteItems();

  useEffect(() => {
    if (assignedSiteRef.current) return;
    if (!connected || !currentShopId) return;
    // 等列表真正加载过一轮再判断，否则 items 是空的会误判「没有 site 商品」
    if (listQuery.isLoading || !listQuery.isFetchedAfterMount) return;
    if (!listQuery.data) return;
    if (items.length === 0 && total === 0) return;

    const hasSiteItems = items.some((item) => item.editModel === "site");
    if (!hasSiteItems) {
      assignedSiteRef.current = true;
      return;
    }

    assignedSiteRef.current = true;
    assignSiteItems
      .mutateAsync({ targetShopId: currentShopId, accountId: status?.accountId ?? null })
      .then((result) => {
        if (result.claimed > 0) {
          toast.success(`已自动分配 ${result.claimed} 个商品到店铺`, {
            description: result.failed
              ? `另有 ${result.failed} 个分配失败，可稍后重试`
              : undefined,
          });
        }
      })
      .catch(() => {
        // 启动期后台动作，不打断用户；下次打开会再试
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connected, currentShopId, listQuery.isFetchedAfterMount, listQuery.data, items, total]);

  /* ---------------- 处理设置 ---------------- */
  // 惰性初始化：先读存档，读不到才用默认值（老版 persistTaskPreferences 的等价物）
  const settingsScopeRef = useRef(operatorId);
  const [scopedSettings, setScopedSettings] = useState(() => ({
    operatorId,
    value: loadSettings(operatorId),
  }));
  const settingsReadyForOperator = scopedSettings.operatorId === operatorId;
  const settings = settingsReadyForOperator ? scopedSettings.value : loadSettings(operatorId);
  const syncedFromServer = useRef(false);
  const pushTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const updateSettings = useCallback((updater: (current: AutomationSettings) => AutomationSettings) => {
    setScopedSettings((previous) => {
      const current = previous.operatorId === operatorId ? previous.value : loadSettings(operatorId);
      return { operatorId, value: updater(current) };
    });
  }, [operatorId]);
  const patchSettings = useCallback((patch: Partial<AutomationSettings>) => {
    updateSettings((prev) => ({ ...prev, ...patch }));
  }, [updateSettings]);

  // 软件账号切换时重新装载本账号的处理参数，避免沿用上一个账号的店铺和模板。
  useLayoutEffect(() => {
    if (settingsScopeRef.current !== operatorId) {
      settingsScopeRef.current = operatorId;
      syncedFromServer.current = false;
      if (pushTimer.current) clearTimeout(pushTimer.current);
      pushTimer.current = null;
      setScopedSettings({ operatorId, value: loadSettings(operatorId) });
      return;
    }
    if (settingsReadyForOperator) saveSettings(scopedSettings.value, operatorId);
  }, [operatorId, scopedSettings, settingsReadyForOperator]);

  /* ---------- 工作流默认值同步（重量/包裹尺寸/尺码图 → 后端） ----------
     后端 save_from_collect_box 读的是 workflow.defaults，不是这里的 localStorage。
     改动这三个值时必须同步过去，否则「界面上调了参数，处理时用的还是旧值」。 */
  const workflowQuery = useWorkflowDefaults(operatorId, connected);
  const saveWorkflow = useSaveWorkflowDefaults(operatorId);
  const sizeChartsQuery = useSizeCharts(connected, operatorId);
  const chartList = useMemo(() => pickCharts(sizeChartsQuery.data), [sizeChartsQuery.data]);
  const defaultChartUrl = pickDefaultUrl(sizeChartsQuery.data);
  const fallbackChart = buildDefaultSizeChart(defaultChartUrl);

  // 首次拿到后端值时回填本地显示（后端为准），之后本地改动再推上去
  useEffect(() => {
    if (
      syncedFromServer.current ||
      !workflowQuery.data?.workflowDefaults ||
      !sizeChartsQuery.data
    ) return;
    const server = workflowQuery.data.workflowDefaults;
    const patch: Partial<AutomationSettings> = {};
    if (typeof server.weightIncrement === "number") patch.weightExtraKg = server.weightIncrement;
    if (server.packageDimensions) {
      patch.lengthCm = server.packageDimensions.packageLength;
      patch.widthCm = server.packageDimensions.packageWidth;
      patch.heightCm = server.packageDimensions.packageHeight;
    }
    const serverChartUrl = server.sizeChartUrl?.trim();
    if (serverChartUrl) {
      const selectedChart = chartList.find((chart) => chart.url.trim() === serverChartUrl);
      if (selectedChart) {
        patch.sizeChartId = selectedChart.id;
      } else if (serverChartUrl === defaultChartUrl) {
        patch.sizeChartId = null;
      } else {
        return;
      }
    }
    if (Object.keys(patch).length > 0) updateSettings((prev) => ({ ...prev, ...patch }));
    syncedFromServer.current = true;
  }, [workflowQuery.data, sizeChartsQuery.data, chartList, defaultChartUrl, updateSettings]);

  // 本地改动 → 推送到后端（防抖 800ms，避免拖动数字时连打）
  useEffect(() => {
    if (
      !connected ||
      !syncedFromServer.current ||
      !settingsReadyForOperator ||
      settingsScopeRef.current !== operatorId
    ) return;
    if (pushTimer.current) clearTimeout(pushTimer.current);
    const saveOperatorId = operatorId;
    pushTimer.current = setTimeout(() => {
      const selectedChart = chartList.find((c) => c.id === settings.sizeChartId);
      const chartUrl = selectedChart?.url ?? (settings.sizeChartId === null ? (fallbackChart?.url ?? "") : "");
      saveWorkflow.mutate(
        {
          weightIncrement: settings.weightExtraKg,
        weightLimit: settings.weightLimitKg,
          packageDimensions: {
            packageLength: settings.lengthCm,
            packageWidth: settings.widthCm,
            packageHeight: settings.heightCm,
          },
          sizeChartUrl: chartUrl,
        },
        {
          onError: (error) => {
            if (settingsScopeRef.current !== saveOperatorId) return;
            toast.error("处理默认设置同步失败", {
              description: `本地设置已保留，服务器处理可能仍会使用旧值。${apiErrorMessage(error)}`,
            });
          },
        }
      );
    }, 800);
    return () => { if (pushTimer.current) clearTimeout(pushTimer.current); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings.weightExtraKg, settings.weightLimitKg, settings.lengthCm, settings.widthCm, settings.heightCm, settings.sizeChartId, connected, operatorId, settingsReadyForOperator]);

  const templatesQuery = useTemplates(connected);
  const templateNames = useMemo(
    () =>
      (templatesQuery.data?.templates ?? [])
        .filter((template) => !template.invalid)
        .map((template) => template.name),
    [templatesQuery.data?.templates]
  );
  const templatesError = templatesQuery.isError
    ? apiErrorMessage(templatesQuery.error)
    : null;

  /* ---------------- 勾选（跨页快照） ---------------- */
  const [selection, setSelection] = useState<Map<string, SelectionEntry>>(() => new Map());
  const selectedKeys = useMemo(() => new Set(selection.keys()), [selection]);

  const toggleItem = useCallback((item: CollectBoxItem) => {
    if (listSelectionBusy) return;
    if (!selectedKeys.has(item.key) && selection.size >= MAX_RUN_ITEMS) {
      toast.warning(`一次最多选择 ${MAX_RUN_ITEMS} 件商品`);
      return;
    }
    setSelection((prev) => {
      const next = new Map(prev);
      if (next.has(item.key)) {
        next.delete(item.key);
      } else {
        next.set(item.key, {
          key: item.key,
          detailId: item.detailId,
          shopId: item.shopId,
          title: item.title,
          commonCollectBoxDetailId: item.commonCollectBoxDetailId ?? null,
        });
      }
      return next;
    });
  }, [listSelectionBusy, selectedKeys, selection.size]);

  /* ---------------- 本地处理态 ---------------- */
  const [stages, setStages] = useState<Record<string, ItemStage>>({});

  // stages 持久化：重启软件后恢复"已完成/待核对"标记，避免用户困惑
  // key = miaoshou:stages:{accountId}，存 { stages, savedAt, runId }
  const stagesAccountRef = useRef<string | null>(null);
  const stagesSaveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // 恢复：只在 stages 还是空且有保存的 accountId 时读一次
  useEffect(() => {
    const accountId = status?.accountId ?? null;
    if (!accountId || stagesAccountRef.current === accountId) return;
    stagesAccountRef.current = accountId;
    try {
      const raw = localStorage.getItem(`miaoshou:stages:${accountId}`);
      if (!raw) return;
      const { stages: saved, savedAt } = JSON.parse(raw) as { stages: Record<string, ItemStage>; savedAt: number };
      // 只恢复 24 小时内的记录
      if (Date.now() - savedAt > 24 * 60 * 60 * 1000) return;
      // 只恢复非 idle 的阶段
      const filtered = Object.fromEntries(
        Object.entries(saved).filter(([, v]) => v === "done" || v === "needs_review")
      );
      if (Object.keys(filtered).length > 0) {
        setStages((prev) => ({ ...filtered, ...prev }));
      }
    } catch { /* ignore */ }
  }, [status?.accountId]);

  // 保存：stages 变化后防抖 500ms 写 localStorage
  useEffect(() => {
    const accountId = status?.accountId ?? null;
    if (!accountId) return;
    if (stagesSaveTimerRef.current) clearTimeout(stagesSaveTimerRef.current);
    stagesSaveTimerRef.current = setTimeout(() => {
      const hasData = Object.values(stages).some((v) => v === "done" || v === "needs_review");
      if (!hasData) return;
      try {
        localStorage.setItem(`miaoshou:stages:${accountId}`, JSON.stringify({ stages, savedAt: Date.now() }));
      } catch { /* ignore */ }
    }, 500);
    return () => { if (stagesSaveTimerRef.current) clearTimeout(stagesSaveTimerRef.current); };
  }, [stages, status?.accountId]);
  // 每件商品完成了哪几步（老版 productStatus 的 textCompleted / imagesCompleted）
  const [progress, setProgress] = useState<Record<string, ItemProgress>>({});
  const [run, setRun] = useState<RunState>(IDLE_RUN);
  const createRunMutation = useCreateAutomationRun();
  // 查找该妙手账号最近的任务，不按当前店铺过滤；任务恢复后沿用它自己的目标店铺。
  const latestRunQuery = useLatestAutomationRun(status?.accountId ?? null, null, connected);
  // 进入自动化页时回源（2026-12-11）：新开的店铺要能立刻选到。
  const shopsQuery = useShops(status?.accountId, { enabled: connected, refresh: connected });

  const recoverRunMutation = useRecoverAutomationRun();
  const startRunItemMutation = useStartAutomationRunItem();
  const recordProcessMutation = useAutomationRunProcessResult();
  const startPublishMutation = useStartAutomationPublish();
  const resumePublishMutation = useResumeAutomationPublish();
  const retryPublishMutation = useRetryAutomationPublish();
  const recordPublishMutation = useAutomationPublishResult();
  const refreshPublishLogsMutation = useRefreshPublishLogs();
  const persistentRunId = useRef<string | null>(null);
  const persistentItems = useRef<Map<string, string>>(new Map());
  const hydratedRunId = useRef<string | null>(null);
  const recoveringRunId = useRef<string | null>(null);
  const startingRunRef = useRef(false);
  const [preparingRun, setPreparingRun] = useState(false);
  const [specificationPrompt, setSpecificationPrompt] = useState<{
    productId: string;
    title: string;
    stale: boolean;
  } | null>(null);
  const specificationResolver = useRef<((value: AutomationPublishConfirmation | null) => void) | null>(null);
  const specificationQuery = useProductDetail(specificationPrompt?.productId ?? null, true);
  const running = run.phase === "running";
  const savedRun = latestRunQuery.data?.run;
  const targetShopId = savedRun?.shopId ?? currentShopId;
  const targetShopName = shopsQuery.data?.shops.find((shop) => shop.shopId === targetShopId)?.name;
  const publishShopName = savedRun
    ? targetShopName ?? "任务目标店铺"
    : targetShopName ?? (currentShopId ? "当前店铺" : "未选择店铺");
  // 两个开关都关着就没有可执行内容：按钮置灰并说明原因（老版 summary-warning）
  const somethingEnabled = settings.textEnabled || settings.imagesEnabled;
  const publishConfigIssue = settings.publishEnabled
    ? !settings.textEnabled
      ? "正式发布前请开启文字处理。"
      : !settings.imagesEnabled
        ? "正式发布前请开启图片处理。"
        : !settings.priceTemplateEnabled || !settings.template?.trim()
          ? "正式发布前请启用并选择定价模板。"
          : null
    : null;
  const stopRef = useRef(false);
  const selectionScopeRef = useRef(status?.accountId ?? null);
  const selectionOperatorRef = useRef(operatorId);
  const executionScopeRef = useRef(0);

  useLayoutEffect(() => {
    const nextAccountId = status?.accountId ?? null;
    if (selectionScopeRef.current === nextAccountId && selectionOperatorRef.current === operatorId) return;
    selectionScopeRef.current = nextAccountId;
    selectionOperatorRef.current = operatorId;
    executionScopeRef.current += 1;
    stopRef.current = true;
    specificationResolver.current?.(null);
    specificationResolver.current = null;
    setSpecificationPrompt(null);
    setSelection(new Map());
    setStages({});
    setProgress({});
    setRun(IDLE_RUN);
    hydratedRunId.current = null;
    recoveringRunId.current = null;
    persistentRunId.current = null;
    persistentItems.current = new Map();
    startingRunRef.current = false;
    setPreparingRun(false);
  }, [status?.accountId, operatorId]);

  useLayoutEffect(() => () => {
    executionScopeRef.current += 1;
    stopRef.current = true;
    specificationResolver.current?.(null);
    specificationResolver.current = null;
  }, []);

  /* ---------------- 客户端筛选 ---------------- */
  const visibleItems = useMemo(() => {
    switch (filter) {
      case "selected":
        return items.filter((item) => selectedKeys.has(item.key));
      case "pending":
        return items.filter((item) => {
          const stage = stages[item.key];
          return stage === undefined || stage === "queued";
        });
      case "running":
        return items.filter((item) => stages[item.key] === "running");
      case "done":
        return items.filter((item) => stages[item.key] === "done");
      case "failed":
        return items.filter((item) => stages[item.key] === "failed");
      case "needs_review":
        return items.filter((item) => stages[item.key] === "needs_review");
      case "all":
      default:
        return items;
    }
  }, [filter, items, selectedKeys, stages]);

  const hydrateRun = useCallback((saved: AutomationRunRecord, keepOtherSelections = false) => {
    if (hydratedRunId.current === saved.id) return;
    hydratedRunId.current = saved.id;
    // **不接管 persistentRunId**。
    //
    // 原来这里写 persistentRunId.current = saved.id，导致每次打开页面、
    // 只要历史任务还在，当前任务就被"绑"到那个旧任务上；用户随后勾一批
    // 全新商品点开始处理，代码仍认为自己在该旧任务里，于是报
    // 「请单独选择上次任务的待处理/待核对商品，或取消选择后开始新任务」，
    // 新商品永远开不了新任务（2026-11-10 负责人反复遇到，两轮都没修掉）。
    //
    // persistentRunId 的语义应该是「当前正在执行的这次任务」，
    // 只有真正开始执行时才绑定（见下面的 createRun / 复用分支）。
    persistentItems.current = new Map(saved.items.map((item) => [item.key, item.id]));
    const nextSelection = new Map(saved.items.filter(retainAutomationSelection).map((item) => [item.key, {
      key: item.key, detailId: item.detailId, shopId: item.shopId, title: item.title,
      // 历史任务记录里没存这个字段，用可选链兜底（恢复老任务时为空）
      commonCollectBoxDetailId: (item as { commonCollectBoxDetailId?: string | null })
        .commonCollectBoxDetailId ?? null,
    }]));
    // 恢复历史任务**绝不动用户的选择列表**。
    //
    // 这里前后改过两版都不对：
    //   v1  return nextSelection            -> 用户勾的新商品被旧任务整个替换掉
    //   v2  把 nextSelection 并进 current   -> 用户的选择里被掺进旧任务商品
    // 两版的结果都是「选中的东西一半属于旧任务」，点开始处理就被
    // 「请单独选择上次任务的待处理/待核对商品」拦下（2026-11-10 负责人
    // 连续三次遇到，每次都是换一批新商品想开新任务）。
    //
    // 恢复历史任务的职责只有两个：恢复「上次结果/进度展示」和「设置项」。
    // 选择哪些商品完全由用户决定 —— 只有本次确实要**续跑**旧任务时，
    // 才由调用方显式传入 keepOtherSelections 去对齐。
    setSelection((current) => {
      if (!keepOtherSelections || current.size === 0) return current;
      const next = new Map(current);
      for (const item of saved.items) next.delete(item.key);
      for (const [key, entry] of nextSelection) next.set(key, entry);
      return next;
    });
    const savedSettings = saved.settings;
    if (!keepOtherSelections) updateSettings((current) => ({
      ...current,
      ...Object.fromEntries(Object.entries(savedSettings).filter(([key, value]) =>
        key in current && typeof value === typeof current[key as keyof AutomationSettings])),
    }));
    const nextStages: Record<string, ItemStage> = {};
    const nextProgress: Record<string, ItemProgress> = {};
    const failures: RunFailure[] = [];
    let done = 0;
    let failed = 0;
    let needsReview = 0;
    let imageDone = 0;
    let textDone = 0;
    for (const item of saved.items) {
      // ## `processStatus === "running"` 不是「待核对」（2026-12-14）
      //
      // 负责人：「为什么会显示待核对我不是之前就说了只显示失败或者成功吗，
      // 自动化结果里面都显示出来了」。
      //
      // 原来这里把 `running` 映射成 `needs_review`（待核对徽章）。
      // 但 2026-12-14 起，主流程发现图片还没跑完时会把条目留成 running
      //（原因写「图片处理中，等待完成」）—— 那是**正常中间态**，不是要人
      // 核对的东西。映射成待核对 → 一屏 20 件全是「待核对」，看着像全挂了。
      //
      // running 现在落到 `queued`（处理中）：等图片线程跑完，
      // 后端 `complete_image_processing` 会把它恢复成 succeeded。
      // 真正需要人看的是 needs_review（图片跑完但有失败张数）。
      const stage: ItemStage = item.processStatus === "failed" || item.publishStatus === "failed" ? "failed"
        : item.processStatus === "needs_review" || item.publishStatus === "needs_review" || item.publishStatus === "running" ? "needs_review"
          : item.processStatus === "succeeded" ? "done"
            : "queued";
      nextStages[item.key] = stage;
      if (stage === "done" || stage === "failed" || stage === "needs_review") done += 1;
      if (stage === "failed") failed += 1;
      if (stage === "needs_review") needsReview += 1;
      const images = item.processResult.images;
      if (images) imageDone += images.submitted ?? 0;
      const textComplete = item.processResult.textDone === true;
      if (textComplete) textDone += 1;
      nextProgress[item.key] = {
        textDone: textComplete,
        imagesDone: Boolean(images && !automationImagesPending(images)
          && (images.completed === true || images.submitted > 0) && images.failed === 0),
        imageFailures: images?.failed ?? 0,
      };
      const reason = item.publishReason || item.processReason;
      if (stage === "failed" || stage === "needs_review") failures.push({
        key: item.key, title: item.title, detailId: item.detailId,
        reason: reason || (stage === "needs_review" ? "处理状态未知，请核对妙手记录后再继续。" : "处理失败"),
      });
    }
    // 计划数按「已提交翻译的实际张数」累加，不用设置上限 × 商品数：
    // 上限（主图+SKU图+详情图 ≤ 9+9+9）只是理论最大值，1 件商品显示 27 张
    // 会让人以为要翻 27 张（负责人 2026-11-09 指出）。还没提交过就是 0。
    const planned = saved.settings.imagesEnabled === true
      ? saved.items.reduce((sum, item) => {
        const images = item.processResult?.images;
        return sum + (typeof images?.requested === "number" ? images.requested : 0);
      }, 0)
      : 0;
    // 上一次任务已彻底结束（没有可续跑的项目）时，状态卡只恢复「设置」，
    // 不恢复上一批的失败/核对信息 —— 那些属于历史，已经在执行历史面板留档。
    //
    // 以前每次打开页面，右下角都堆着上一次的失败原因，运营会以为「这次又坏了」
    // （负责人 2026-11-10 要求：下一个任务开始时右边直接重置）。
    const resumableCount = saved.items.filter((item) =>
      item.processStatus === "queued" || item.processStatus === "needs_review").length;
    const isInFlight = saved.status === "running";
    const keepHistory = isInFlight || saved.status === "queued" || resumableCount > 0;
    if (!keepHistory) {
      // 恢复终态标记，让卡片重启或切换标签页回来后仍显示"完成/失败/待核对"徽章。
      // 之前这里直接 setStages({}) 会把所有徽章清掉，导致用户看到的结果消失。
      const terminalStages: Record<string, ItemStage> = {};
      for (const item of saved.items) {
        const stage: ItemStage =
          item.processStatus === "failed" || item.publishStatus === "failed" ? "failed"
          : item.processStatus === "needs_review" || item.publishStatus === "needs_review"
            || item.publishStatus === "running" ? "needs_review"
          : item.processStatus === "succeeded" ? "done"
          : "queued";
        if (stage === "done" || stage === "needs_review" || stage === "failed") {
          terminalStages[item.key] = stage;
        }
      }
      setStages(terminalStages);
      setProgress({});
      setRun({
        phase: "idle",
        total: 0, done: 0, failed: 0,
        startedAt: null, endedAt: null,
        imageDone: 0, imagePlanned: 0, textDone: 0,
        stage: "等待开始",
        failures: [], failedKeys: [],
      });
      return;
    }
    setStages(nextStages);
    setProgress(nextProgress);
    // 如果数据库里 run.status 是 "running"（会话崩溃时留下的），
    // 但所有 item 已经有终态（succeeded/failed/needs_review），
    // 就说明任务实际上已跑完，只是本地没来得及更新状态。
    // 这种情况应该显示「已完成」而不是「已停止」，
    // 否则用户每次打开都会看到「已停止」+「0% 进度」（2026-11-13 实测）。
    const allItemsTerminal = saved.items.length > 0 && saved.items.every(
      (item) => item.processStatus === "succeeded" || item.processStatus === "failed"
        || item.processStatus === "needs_review",
    );
    // 用函数式更新：若当前 run.phase 已是 "running"（用户刚点了「开始处理」
    // 而 latestRunQuery 恰好在此时回来），绝不用历史快照覆盖正在跑的状态。
    const anyImageCompleted = saved.settings.imagesEnabled === true
      && saved.items.some((item) => item.processResult?.images?.completed === true);
    setRun((prev) => {
      if (prev.phase === "running") return prev;
      return {
        ...prev,
        phase: (isInFlight && !allItemsTerminal) || saved.status === "queued" ? "stopped" : "done",
        total: saved.items.length, done, failed, needsReview,
        startedAt: saved.createdAt * 1000,
        endedAt: saved.finishedAt ? saved.finishedAt * 1000 : Date.now(),
        imageDone, imagePlanned: planned, textDone,
        imagingComplete: anyImageCompleted || undefined,
        stage: needsReview ? `${needsReview} 项待核对` : "已恢复上次运行",
        failedKeys: failures.map((failure) => failure.key), failures,
      };
    });
    // 恢复历史运行时，图片翻译可能是后台异步跑完的：这里按「真实图片任务数」
    // 对齐一次进度（计划数不是 9+9+9 的上限，而是实际提交翻译的张数）。
    const scope = executionScopeRef.current;
    void (async () => {
      const apiBase = resolveApiBase();
      const token = resolveToken();
      let total = 0, ready = 0, failedJobs = 0;
      let hasDurableImages = false;
      for (const item of saved.items) {
        if (scope !== executionScopeRef.current || persistentRunId.current !== saved.id) return;
        const images = item.processResult.images;
        if (typeof images?.completed === "boolean") {
          hasDurableImages = true;
          total += images.requested;
          ready += images.completed && images.failed === 0 ? images.submitted
            : images.jobs.filter((job) => job.status === "ready").length;
          failedJobs += images.failed;
          continue;
        }
        if (!item.productId) continue;
        try {
          const resp = await fetch(
            `${apiBase}/api/v1/images/jobs?productId=${encodeURIComponent(item.productId)}`,
            { headers: token ? { Authorization: `Bearer ${token}` } : {} },
          );
          if (resp.ok) {
            const data = await resp.json();
            const jobs: Array<{ status?: string }> = data.jobs || data.items || [];
            total += jobs.length;
            for (const j of jobs) {
              if (j.status === "ready") ready += 1;
              else if (j.status === "failed" || j.status === "unknown") failedJobs += 1;
            }
          }
        } catch { /* 忽略 */ }
      }
      if (scope === executionScopeRef.current && persistentRunId.current === saved.id
        && (total > 0 || hasDurableImages)) {
        setRun((prev) => ({
          ...prev,
          imageDone: ready, imagePlanned: total, imageFailed: failedJobs,
          // hasDurableImages が true = 画像スレッドが実際に完了した証拠（submitted=0 も含む）。
          // これがないと imagePlanned=0 → imagesDone=false のまま batchPercent が 100% にならない。
          // 中国語注释：hasDurableImages=true はimage线程明确写了 completed 字段，
          // 即使实际提交 0 张也算真的「完成」，区别于还没跑的初始状态。
          ...(hasDurableImages ? { imagingComplete: true } : {}),
        }));
      }
    })();
  }, [updateSettings]);

  useEffect(() => {
    const saved = latestRunQuery.data?.run;
    if (running || startingRunRef.current || !saved || hydratedRunId.current === saved.id || recoveringRunId.current === saved.id || userResetRunIds.has(saved.id)) return;
    // queued 或已终态（failed/done/stopped/needs_review）→ 直接 hydrate，不走 recover API。
    // recover API 只在任务真正被中断（status === "running"）时才有意义：
    // 它的工作是把卡在 running 的 item 重置为 failed，对已终态的任务是纯 no-op，
    // 但调用本身要等一次网络往返，就是用户看到「正在恢复」卡住的原因。
    if (saved.status !== "running") {
      hydrateRun(saved);
      return;
    }
    recoveringRunId.current = saved.id;
    const scope = executionScopeRef.current;
    void (async () => {
      try {
        const recovered = (await recoverRunMutation.mutateAsync(saved.id)).run;
        if (scope !== executionScopeRef.current) return;
        hydrateRun(recovered);
      } catch {
        if (scope !== executionScopeRef.current) return;
        hydrateRun(saved);
      }
      recoveringRunId.current = null;
    })();
  }, [latestRunQuery.data?.run, recoverRunMutation, hydrateRun, running]);

  const selectVisible = useCallback(() => {
    if (listSelectionBusy) return;
    const allSelected = visibleItems.length > 0 && visibleItems.every((item) => selection.has(item.key));
    const additions = allSelected ? 0 : visibleItems.filter((item) => !selection.has(item.key)).length;
    const available = Math.max(0, MAX_RUN_ITEMS - selection.size);
    if (additions > available) {
      toast.warning(`一次最多选择 ${MAX_RUN_ITEMS} 件商品`, {
        description: available > 0
          ? `已保留现有选择，并从本页补选 ${available} 件。`
          : "已保留现有选择，请取消部分商品后再继续。",
      });
    }
    setSelection((prev) => {
      const next = new Map(prev);
      const allSelected = visibleItems.length > 0 && visibleItems.every((item) => next.has(item.key));
      let remaining = Math.max(0, MAX_RUN_ITEMS - next.size);
      for (const item of visibleItems) {
        if (allSelected) {
          next.delete(item.key);
        } else if (!next.has(item.key) && remaining > 0) {
          next.set(item.key, {
            key: item.key,
            detailId: item.detailId,
            shopId: item.shopId,
            title: item.title,
            commonCollectBoxDetailId: item.commonCollectBoxDetailId ?? null,
          });
          remaining -= 1;
        }
      }
      return next;
    });
  }, [listSelectionBusy, selection, visibleItems]);

  /* ---------------- 真正执行：串行处理入仓 ---------------- */
  const processItem = useProcessCollectItem();
  const publish = usePublish();
  // 入库时产品标准的自动修复记录，攒到批次结束统一提示。
  // 逐件弹 toast 会刷屏；完全不提示又会让「价格被 +2、重量被压到上限」
  // 这些自动改动变成暗箱操作。所以按件收集，收口时汇总一次。
  const standardNotesRef = useRef<Array<{
    title: string;
    kind: "fixed" | "remaining" | "skipped" | "recollect";
    detail: string;
  }>>([]);
  // 新任务跟随顶部店铺，恢复任务继续使用创建时保存的目标店铺。

  const requestSpecificationConfirmation = useCallback((
    productId: string,
    title: string,
    stale: boolean,
  ): Promise<AutomationPublishConfirmation | null> => new Promise((resolve) => {
    if (specificationResolver.current) specificationResolver.current(null);
    specificationResolver.current = resolve;
    setSpecificationPrompt({ productId, title, stale });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.warehouse.all,
    });
  }), [queryClient]);

  const resolveSpecificationPrompt = (value: AutomationPublishConfirmation | null): void => {
    specificationResolver.current?.(value);
    specificationResolver.current = null;
    setSpecificationPrompt(null);
  };

  const recordStoppedPublish = async (input: { runId: string; itemId: string }): Promise<void> => {
    try {
      await recordPublishMutation.mutateAsync({
        ...input, status: "needs_review",
        reason: "已停止，客户端未发送正式发布请求；请核对处理记录后继续。",
      });
    } catch { /* 请求结果不确定时，恢复接口会将遗留 running 转为待核对。 */ }
  };

  const startOrResumePublish = async (
    input: { runId: string; itemId: string; productId: string; title: string; resume: boolean },
  ): Promise<"started" | "skipped" | "stopped"> => {
    const scope = executionScopeRef.current;
    let confirmation: AutomationPublishConfirmation | undefined;
    while (true) {
      if (scope !== executionScopeRef.current || stopRef.current) return "stopped";
      try {
        const request = {
          runId: input.runId,
          itemId: input.itemId,
          ...(confirmation ?? {}),
        };
        if (input.resume) await resumePublishMutation.mutateAsync(request);
        else await startPublishMutation.mutateAsync(request);
        if (scope !== executionScopeRef.current) return "stopped";
        if (stopRef.current) {
          await recordStoppedPublish({ runId: input.runId, itemId: input.itemId });
          return "stopped";
        }
        return "started";
      } catch (error) {
        if (scope !== executionScopeRef.current) return "stopped";
        if (stopRef.current) {
          await recordStoppedPublish({ runId: input.runId, itemId: input.itemId });
          return "stopped";
        }
        if (!isApiError(error) || error.code !== "QUALITY_REVIEW_REQUIRED") throw error;
        confirmation = await requestSpecificationConfirmation(
          input.productId,
          input.title,
          error.details?.confirmationStale === true,
        ) ?? undefined;
        if (!confirmation) return "skipped";
      }
    }
  };

  const setPublishQueued = (key: string): void => {
    setStages((prev) => ({ ...prev, [key]: "queued" }));
  };

  const resumePublishTargets = async (
    targets: SelectionEntry[], saved: AutomationRunRecord,
  ): Promise<void> => {
    const scope = executionScopeRef.current;
    const failures: RunFailure[] = [];
    let submitted = 0;
    setRun({
      phase: "running", total: targets.length, done: 0, failed: 0,
      startedAt: Date.now(), endedAt: null, imageDone: 0, imagePlanned: 0,
      stage: "检查图片并续发…", failures: [], failedKeys: [],
    });
    const targetKeys = new Set(targets.map((target) => target.key));
    const retainedKeys = new Set(targetKeys);
    for (const [index, target] of targets.entries()) {
      if (scope !== executionScopeRef.current) return;
      if (stopRef.current) break;
      const item = saved.items.find((candidate) => candidate.key === target.key);
      if (!item) continue;
      const action = pendingAutomationPublishAction(item);
      if (!action) continue;
      setRun((prev) => ({
        ...prev,
        stage: `${action === "resume" ? "续发" : action === "retry" ? "重试发布" : "发布"}：${target.title || target.detailId}`,
      }));
      let resumed = false;
      try {
        if (action === "retry") {
          await retryPublishMutation.mutateAsync({ runId: saved.id, itemId: item.id });
          if (scope !== executionScopeRef.current) return;
        }
        const resume = action === "resume";
        const started = await startOrResumePublish({
          runId: saved.id,
          itemId: item.id,
          productId: String(item.productId ?? ""),
          title: target.title || item.title || target.detailId,
          resume,
        });
        if (scope !== executionScopeRef.current) return;
        if (started === "stopped" || stopRef.current) {
          if (started === "started") {
            await recordStoppedPublish({ runId: saved.id, itemId: item.id });
            if (scope !== executionScopeRef.current) return;
          }
          setPublishQueued(target.key);
          break;
        }
        if (started === "skipped") {
          setPublishQueued(target.key);
          failures.push({
            key: target.key,
            title: target.title || item.title || "",
            detailId: target.detailId,
            reason: "已跳过本次发布；商品保留在待发布队列，可再次选择后继续。",
          });
          setRun((prev) => ({
            ...prev,
            done: index + 1,
            needsReview: failures.length,
            failures: [...failures],
          }));
          continue;
        }
        resumed = true;
        const response = await publish.mutateAsync({
          items: [{ warehouseId: String(item.productId) }],
          accountId: saved.accountId,
          shopId: saved.shopId,
          confirm: true,
          claimOnly: false,
        });
        if (scope !== executionScopeRef.current) return;
        submitted += response.published.length;
        const outcome = automationPublishOutcome(response);
        await recordPublishMutation.mutateAsync({
          runId: saved.id,
          itemId: item.id,
          status: outcome.status,
          reason: outcome.reason,
          result: {
            batchId: response.batchId,
            published: response.published,
            failures: response.failures,
          },
        });
        if (scope !== executionScopeRef.current) return;
        if (outcome.accepted) retainedKeys.delete(target.key);
        setStages((previous) => ({ ...previous, [target.key]: outcome.status }));
        failures.push({
          key: target.key, title: target.title || "", detailId: target.detailId,
          reason: outcome.reason,
        });
      } catch (error) {
        if (scope !== executionScopeRef.current) return;
        const reason = apiErrorMessage(error);
        if (resumed) {
          try {
            await recordPublishMutation.mutateAsync({
              runId: saved.id, itemId: item.id, status: "needs_review", reason,
            });
          } catch { /* Recovery keeps ambiguous publish submissions from being retried. */ }
          if (scope !== executionScopeRef.current) return;
          setStages((previous) => ({ ...previous, [target.key]: "needs_review" }));
        }
        if (!resumed) {
          setPublishQueued(target.key);
        }
        failures.push({ key: target.key, title: target.title || "", detailId: target.detailId, reason });
      }
      setRun((prev) => ({
        ...prev,
        done: index + 1,
        needsReview: failures.length,
        failures: [...failures],
      }));
    }
    if (scope !== executionScopeRef.current) return;
    setRun((prev) => ({
      ...prev, phase: stopRef.current ? "stopped" : "done", endedAt: Date.now(),
      stage: stopRef.current ? "已停止，未发布商品已保留"
        : submitted > 0 ? `已提交续发 ${submitted} 件，等待妙手回执`
        : failures.length > 0 ? `${failures.length} 项需检查` : "续发完成",
    }));
    // 仅移除已明确受理的项目；失败和未知结果仍选中，但未知状态不会自动重发。
    setSelection((current) => new Map([...current].filter(([key]) =>
      !targetKeys.has(key) || retainedKeys.has(key))));
    if (failures.length > 0) {
      toast.warning(`续发完成，${failures.length} 项需要检查`, {
        description: failures.map((failure) => failure.reason).join("；"),
      });
    } else if (submitted > 0) {
      toast.info(`已提交续发 ${submitted} 件`, {
        description: "平台最终状态以发布记录回执为准。",
      });
    }
  };

  const executeRun = async (): Promise<void> => {
    const scope = executionScopeRef.current;
    if (listSelectionBusy || selectionScopeRef.current !== (status?.accountId ?? null)) {
      toast.info("采集箱正在加载，请稍后再开始");
      return;
    }
    if (!connected) {
      toast.warning("请先连接妙手");
      return;
    }
    const targets = [...selection.values()];
    if (targets.length === 0) {
      toast.warning("请先勾选要处理的商品");
      return;
    }
    if (targets.length > MAX_RUN_ITEMS) {
      toast.warning(`一次最多处理 ${MAX_RUN_ITEMS} 件商品`, {
        description: "请取消部分选择后再开始任务。",
      });
      return;
    }
    if (publishConfigIssue) {
      toast.warning(publishConfigIssue);
      return;
    }
    const savedRun = latestRunQuery.data?.run;
    if (latestRunQuery.isLoading || recoverRunMutation.isPending
      || recoveringRunId.current !== null
      || (savedRun && savedRun.status === "running" && hydratedRunId.current !== savedRun.id)) {
      toast.info("正在恢复上次任务，请稍后再开始", { id: "run-recovering" });
      return;
    }
    const resumable = savedRun?.items.filter((item) => pendingAutomationPublishAction(item) !== null) ?? [];
    const resumableKeys = new Set(resumable.map((item) => item.key));
    if (targets.some((target) => resumableKeys.has(target.key))) {
      if (targets.some((target) => !resumableKeys.has(target.key))) {
        console.warn("[AUTOMATION-BLOCK] 请只选择同一任务中待发布或续发的商品",
          { targets: targets.map((t) => t.key), resumable: [...resumableKeys] });
        toast.warning("请只选择同一任务中待发布或续发的商品");
        return;
      }
      if (!savedRun) return;
      stopRef.current = false;
      await resumePublishTargets(targets, savedRun);
      return;
    }
    let durableRun: AutomationRunRecord | null = null;
    // 只有在「本次要处理的商品确实落在那个旧任务里」时，才考虑复用旧任务。
    // 旧判断只看 persistentRunId 和 savedRun.id 是否相等，用户换一批新商品后
    // 仍会走复用分支，于是被判成「请单独选择上次任务的待处理商品」，
    // 新商品根本处理不了（2026-11-10 负责人实测：换了 3 个新成品一直报错）。
    const overlapsSavedRun = Boolean(savedRun) && targets.some(
      (target) => savedRun!.items.some((item) => item.key === target.key));
    // 判断「要不要复用旧任务」只看**选中的商品是否落在那个旧任务里**，
    // 不再看 persistentRunId：那个 ref 现在只在真正开始执行时才绑定
    // （见 hydrateRun 的注释），拿它当条件会让「接着跑旧任务」失效。
    if (overlapsSavedRun && savedRun) {
      const previous = new Map(savedRun.items.map((item) => [item.key, item]));
      // 只有「发布侧」不确定才必须拦：发布结果未知时重跑处理会掩盖真实状态。
      // 处理侧的 needs_review（如客户端超时导致没拿到响应）是可以在核对后重跑的，
      // 不再一刀切拦住，否则这类商品永远只能新建任务、还会被旧任务反复恢复卡住。
      if (targets.some((target) => {
        const item = previous.get(target.key);
        return item?.publishStatus === "needs_review"
          || item?.publishStatus === "running"
          || item?.publishStatus === "failed";
      })) {
        console.warn("[AUTOMATION-BLOCK] 请先刷新发布回执",
          { targets: targets.map((t) => t.key),
            items: targets.map((t) => { const i = previous.get(t.key); return i ? { key: i.key, pub: i.publishStatus } : null; }) });
        toast.warning("请先刷新发布回执；只有妙手确认失败或取消后才能重试，避免重复上架");
        return;
      }
      // 处理已成功且没有待发布动作的，不允许重复处理（避免重复加重量）。
      if (targets.some((target) => {
        const item = previous.get(target.key);
        return item?.processStatus === "succeeded"
          && pendingAutomationPublishAction(item) === null;
      })) {
        console.warn("[AUTOMATION-BLOCK] 所选商品已有成功处理记录",
          { targets: targets.map((t) => t.key),
            items: targets.map((t) => { const i = previous.get(t.key); return i ? { key: i.key, proc: i.processStatus } : null; }) });
        toast.warning("所选商品已有成功处理记录，请取消已完成商品后再开始新任务");
        return;
      }
      // 可复用的旧任务条目：queued（还没跑）、needs_review（结果不确定）、failed（失败可重试）
      const reusable = new Set(savedRun.items
        .filter((item) => item.processStatus === "queued" || item.processStatus === "needs_review" || item.processStatus === "failed")
        .map((item) => item.key));
      const resumesSavedRun = targets.length > 0 && targets.every((target) => reusable.has(target.key));
      if (resumesSavedRun) {
        durableRun = savedRun;
        // 续跑旧任务时必须绑定 persistentRunId，否则下面的 worker 拿不到
        // runId 去调 startRunItemMutation，会直接抛「任务记录缺少商品明细，
        // 已停止」导致整批失败（2026-11-13 续跑 11 件全挂在这里）。
        persistentRunId.current = savedRun.id;
        persistentItems.current = new Map(savedRun.items.map((item) => [item.key, item.id]));
      } else if (targets.some((target) => reusable.has(target.key))) {
        console.warn("[AUTOMATION-BLOCK] 请单独选择上次任务的待处理商品",
          { targets: targets.map((t) => t.key), reusable: [...reusable],
            savedRunId: savedRun.id, persistentRunId: persistentRunId.current,
            overlapsSavedRun, savedItems: savedRun.items.map((i) => ({ key: i.key, proc: i.processStatus })) });
        toast.warning("请单独选择上次任务的待处理/待核对商品，或取消选择后开始新任务");
        return;
      }
    }
    if (!durableRun) {
      // 新任务使用当前页面上下文；恢复任务则完全使用下方的持久化快照。
      if (settings.publishEnabled && !currentShopId) {
        toast.warning("请先在顶部选择当前店铺");
        return;
      }
      if (settings.publishEnabled && !shopsQuery.data?.shops.some((shop) => shop.shopId === currentShopId)) {
        toast.warning("当前店铺不可用，请重新选择店铺");
        return;
      }
      const targetShopId = currentShopId ?? targets[0].shopId;
      try {
        durableRun = (await createRunMutation.mutateAsync({
          accountId: status?.accountId ?? "",
          shopId: targetShopId,
          settings: { ...settings },
          items: targets.map(({ key, detailId, shopId, title }) => ({ key, detailId, shopId, title })),
        })).run;
        if (scope !== executionScopeRef.current) return;
      } catch (error) {
        if (scope !== executionScopeRef.current) return;
        toast.error(`无法保存任务：${apiErrorMessage(error)}`);
        return;
      }
      persistentRunId.current = durableRun.id;
      hydratedRunId.current = durableRun.id;
      persistentItems.current = new Map(durableRun.items.map((item) => [item.key, item.id]));
    }

    const runSettings = {
      ...DEFAULT_SETTINGS,
      ...Object.fromEntries(Object.entries(durableRun.settings).filter(([key, value]) =>
        key in DEFAULT_SETTINGS && typeof value === typeof DEFAULT_SETTINGS[key as keyof AutomationSettings])),
    } as AutomationSettings;
    if (runSettings.publishEnabled && (
      !runSettings.textEnabled || !runSettings.imagesEnabled
      || !runSettings.priceTemplateEnabled || !runSettings.template?.trim()
    )) {
      toast.warning("此任务的发布配置不完整，请检查文字、图片和定价模板设置后重新创建任务。");
      return;
    }
    // 计划数先置 0，等第一件商品真的提交翻译后按「实际提交张数」累计。
    // 用设置上限（主图+SKU图+详情图，最多 9+9+9=27）当分母是错的：
    // 那是理论最大值，实际能翻几张要 OCR 挑完才知道
    // （负责人 2026-11-09 指出：1 件商品显示 27 张，明显不对）。
    const plannedImages = 0;
    stopRef.current = false;
    standardNotesRef.current = [];
    // 只把本次选中的项标成 queued，**不能整体覆盖** stages。
    //
    // 2026-11-27 负责人口径：「这前面两个明明已经完成了，上面也有显示完成的标志，
    // 为什么我处理别的完成的标准又消失了」。
    //
    // 原来这里是 `setStages(Object.fromEntries(...))`，等于把整个徽章表换成
    // 新一批的 queued —— 之前处理完处于 done/failed 的商品徽章被一并抹掉，
    // 界面上就"消失"了。当前状态在服务端（automation_run_items.process_status）
    // 是好的，纯属前端把别人的结论覆盖了。
    //
    // 现在合并：已知的终态（done / failed / needs_review）保留，只覆盖本次
    // 要跑的项。这样边处理边回看历史也不会互相冲掉。
    setStages((prev) => {
      const next: Record<string, ItemStage> = { ...prev };
      for (const target of targets) {
        // 真要被重跑的项，旧结论本来就作废，照常重置为 queued。
        next[target.key] = "queued";
      }
      return next;
    });
    setRun({
      phase: "running",
      total: targets.length,
      done: 0,
      failed: 0,
      startedAt: Date.now(),
      endedAt: null,
      imageDone: 0,
      imagePlanned: plannedImages,
      stage: "准备处理…",
      failures: [],
      failedKeys: [],
    });

    let done = 0;
    let failed = 0;
    let imageDone = 0;
    let textDone = 0;
    let imageFailures = 0;
    let publishIssues = 0;
    let publishSubmitted = 0;
    const failedKeys: string[] = [];
    const failures: RunFailure[] = [];
    const retainedKeys = new Set<string>();
    // 后台异步翻译的商品 id：文字/价格已成功，图片在后台跑，结束后轮询进度
    const queuedImageProducts: string[] = [];
    const queuedImageKeys = new Set<string>();
    // 实际需要翻译的总张数：按每件提交后返回的 requested 累加。
    // 不能用「设置上限 × 商品数」当分母（那是 9+9+9 的理论最大值）。
    let imagePlannedActual = 0;

    // 多件商品并行（负责人口径 2026-11-12：「可以多件商品并行处理」）。
    //
    // 单件的耗时瓶颈全在妙手接口往返（约 12 秒）和 AI 翻译（20-30 秒/张），
    // 本地计算不到 1 秒。一件在等上游响应时，另一件完全可以同时在跑 ——
    // 这是唯一有效的提速手段。
    //
    // 后端锁按「账号 + 商品」加（automation-process:{account}:{key}），
    // 不同商品之间不互斥，并发是安全的。
    //
    // 实现：把串行 for 改成「取号 + 并发池」。每个 worker 循环取下一个
    // 未处理商品，直到取完或用户停止。itemConcurrency=1 时行为与原来完全一致。
    const parallel = Math.max(1, Math.min(5, Math.trunc(runSettings.itemConcurrency || 1)));
    const queue = [...targets];
    const takeNext = (): (typeof targets)[number] | undefined => queue.shift();
    // 全批中止标志：一个 worker 判定要停（用户点了停止/页面已切走），
    // 其他 worker 也要停，不能让它们继续处理下一件。
    let batchAborted = false;
    const worker = async (): Promise<void> => {
      for (let target = takeNext(); target && !batchAborted; target = takeNext()) {
      if (scope !== executionScopeRef.current) { batchAborted = true; break; }
      if (stopRef.current) {
        batchAborted = true;
        break;
      }

      setStages((prev) => ({ ...prev, [target.key]: "running" }));
      setRun((prev) => ({
        ...prev,
        stage: `处理中：${target.title || target.detailId}`,
      }));

      let processResponseReceived = false;
      try {
        const runId = persistentRunId.current;
        const itemId = persistentItems.current.get(target.key);
        if (!runId || !itemId) throw new Error("任务记录缺少商品明细，已停止以免丢失执行状态");
        await startRunItemMutation.mutateAsync({ runId, itemId });
        if (scope !== executionScopeRef.current) { batchAborted = true; break; }
        // 串行 await：一件处理完再下一件，避免后端并发写库
        const result = await processItem.mutateAsync({
          detailId: target.detailId,
          request: {
            shopId: target.shopId,
            // site 模式商品（还没分配到店铺）自动认领到当前店铺（2026-11-21）。
            //
            // 负责人的要求：「自动化处理不能默认给他选择一个店铺吗」。
            // 妙手采集箱里那类商品 shopId 是空的，原来根本处理不了 ——
            // 用户只能先去妙手界面手动分配店铺。
            //
            // 现在把当前店铺（顶部选择器）作为兜底传下去：后端看到 shopId 为空
            // 且有 targetShopId，就先 claim_to_shop 认领到这家店，再正常入库。
            // 实测有效：认领后 editModel 从 site 变 shop，后续流程完全不变。
            //
            // 只在 shopId 为空时才真的用得上，普通商品传了也无副作用。
            targetShopId: target.shopId ? null : currentShopId || null,
            // 货源链接只能从公共采集箱取，ID 在列表行里，带过去
            commonCollectBoxDetailId: target.commonCollectBoxDetailId ?? null,
            accountId: durableRun.accountId,
            language: runSettings.textEnabled ? runSettings.language : null,
            template:
              runSettings.priceTemplateEnabled && runSettings.template ? runSettings.template : null,
            save: true,
            // 勾了「图片」才提交翻译；不勾就是纯文字处理
            processImages: runSettings.imagesEnabled,
            mainImageCount: runSettings.mainImageCount,
            skuImageCount: runSettings.skuImageCount,
            detailImageCount: runSettings.detailImageCount,
            // 批量自动化是无人值守，主图 OCR 的「待复核」不该把整件拦下；
            // 但 OCR 本身必须照跑 —— 它决定哪些图无中文/是重复图要剔掉、
            // 哪些图才拿去翻译（老版就是这么做的）。
            // 用 allowImageReview（放行复核但保留 OCR 删图），
            // 不能用 skipImageReview（那是连 OCR 都不跑，会把 27 张全提交去翻译）。
            allowImageReview: true,
            // 把并行件数告诉后端，让图片线程信号量与文字阶段一致
            itemConcurrency: parallel,
          },
        });
        if (scope !== executionScopeRef.current) { batchAborted = true; break; }
        processResponseReceived = true;
        // 产品标准自动修复的提示（后端 product_standard 在落库前跑
        // validate → repair → 再 validate）。批量自动化里操作者看不到单件的
        // 返回体，所以必须在这里收集「改了什么」和「还差什么」，
        // 否则价格被 +2MYR、重量被压到品类上限这些动作是隐形的。
        // 逐件弹 toast 会刷屏，攒起来在批次结束时统一提示。
        const repair = result.standardRepair;
        const itemLabel = target.title || target.detailId;
        if (repair?.fixes?.length) {
          standardNotesRef.current.push({ title: itemLabel, kind: "fixed", detail: repair.fixes.join("、") });
        }
        if (repair?.after?.length) {
          standardNotesRef.current.push({ title: itemLabel, kind: "remaining", detail: repair.after.join("、") });
        }
        if (repair?.error) {
          standardNotesRef.current.push({ title: itemLabel, kind: "skipped", detail: repair.error });
        }
        if (result.product?.needsRecollect) {
          standardNotesRef.current.push({
            title: itemLabel,
            kind: "recollect",
            detail: result.product.needsRecollectReason || "数据缺失，需要重新采集",
          });
        }
        if (runSettings.publishEnabled && (
          result.saved !== true
          || (result.product?.draftVerified !== true && !automationImagesPending(result.images))
          || !result.product?.id
        )) {
          throw new Error("商品草稿未通过保存与读回核验，已阻止发布；请检查妙手商品记录后再继续。");
        }
        // 先保存处理记录；图片草稿的最终核验由后台完成，发布仍等待持久化结果。
        const imagesQueued = automationImagesPending(result.images);
        const failedImages = !imagesQueued && runSettings.imagesEnabled && (result.images?.failed ?? 0) > 0;
        const imageFailureReason = failedImages
          ? `图片处理失败 ${result.images?.failed} 张，已阻止发布；请先重试失败图片并核对结果。`
          : "";
        await recordProcessMutation.mutateAsync({
          runId, itemId, status: failedImages ? "failed" : "succeeded",
          reason: imageFailureReason,
          productId: result.product?.id ? String(result.product.id) : null,
          result: {
            textDone: runSettings.textEnabled,
            images: result.images ?? null,
            saved: result.saved,
            draftVerified: result.product?.draftVerified,
          },
        });
        if (scope !== executionScopeRef.current) { batchAborted = true; break; }
        // 只有真的提交了翻译任务才算「图片处理完成」。
        // 之前这里加的是商品自带图片数，勾不勾「图片」数字都涨，等于假数据。
        if (automationImagesPending(result.images) && result.product?.id) {
          queuedImageProducts.push(String(result.product.id));
          queuedImageKeys.add(target.key);
        } else {
          imageDone += result.images?.submitted ?? 0;
          if (runSettings.imagesEnabled && result.images && result.images.failed > 0) {
            imageFailures += result.images.failed;
          }
        }
        // 状态判定：**勾了图片就得等图片也完成**才算 done。
        // 原来的写法无条件置 done，于是「文字几秒跑完、图片还在后台翻」时
        // 卡片立刻显示「完成」，右侧却写「识别中…」，两边自相矛盾
        // （负责人 2026-11-10 连续三次指出这一点）。
        //   · 勾了文字+图片 → 图片还没完 → 保持 running（显示「图片处理中」）
        //   · 只勾文字     → 文字完成即 done
        //   · 只勾图片     → 图片完成即 done
        const imageNeedsWait = runSettings.imagesEnabled
          && automationImagesPending(result.images)
          && Boolean(result.product?.id);
        setStages((prev) => ({
          ...prev,
          [target.key]: imageNeedsWait ? ("running" as ItemStage) : ("done" as ItemStage),
        }));
        // 记下这一步到底做成了什么：文字译了没、图片交上去几张、失败几张。
        // 只记一个 done，界面就没法区分「全好了」和「文字好了图片全挂」。
        if (runSettings.textEnabled) textDone += 1;
        // 实际提交了几张，分母就加几张 —— 进度条从一开始就是真实数字。
        if (runSettings.imagesEnabled) imagePlannedActual += result.images?.requested ?? 0;
        setProgress((prev) => ({
          ...prev,
          [target.key]: {
            textDone: runSettings.textEnabled,
            imagesDone: imagesQueued
              ? false
              : runSettings.imagesEnabled
                ? (result.images?.failed ?? 0) === 0 && (result.images?.completed === true
                  || (result.images?.submitted ?? 0) > 0)
                : false,
            imageFailures: result.images?.failed ?? 0,
          },
        }));

        if (failedImages) {
          failed += 1;
          failedKeys.push(target.key);
          failures.push({
            key: target.key,
            title: target.title || "",
            detailId: target.detailId,
            reason: imageFailureReason,
          });
          setStages((prev) => ({ ...prev, [target.key]: "failed" }));
          done += 1;
          flushSync(() => {
            setRun((prev) => ({
              ...prev,
              done: prev.done + 1,
              failed,
              imageDone,
              imagePlanned: imagePlannedActual,
              textDone,
              failedKeys: [...failedKeys],
              failures: [...failures],
            }));
          });
          continue;
        }

        // 异步图片任务尚未回写处理结果时，不发布旧图版本。
        if (runSettings.publishEnabled) {
          const warehouseId = result.product?.id;
          if (warehouseId) {
            const pendingImages = automationImagesPending(result.images);
            if (pendingImages) {
              const reason = "正在处理图片并核验妙手草稿，完成后继续发布。";
              try {
                await recordPublishMutation.mutateAsync({ runId, itemId, status: "needs_review", reason });
              } catch {
                // 恢复接口会把“处理成功、发布仍排队”的项目转为待核对。
              }
              if (scope !== executionScopeRef.current) { batchAborted = true; break; }
            } else {
              setRun((prev) => ({ ...prev, stage: `正式发布：${target.title || target.detailId}` }));
              try {
                const started = await startOrResumePublish({
                  runId,
                  itemId,
                  productId: String(warehouseId),
                  title: target.title || target.detailId,
                  resume: false,
                });
                if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                if (started === "stopped" || stopRef.current) {
                  if (started === "started") await recordStoppedPublish({ runId, itemId });
                  if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                  retainedKeys.add(target.key);
                  setPublishQueued(target.key);
                  done += 1;
                  break;
                }
                if (started === "skipped") {
                  publishIssues += 1;
                  retainedKeys.add(target.key);
                  setPublishQueued(target.key);
                  failures.push({
                    key: target.key,
                    title: (target.title || "") + "（已跳过发布）",
                    detailId: target.detailId,
                    reason: "已跳过本次发布；商品保留在待发布队列，可再次选择后继续。",
                  });
                  done += 1;
                  flushSync(() => {
                    setRun((prev) => ({
                      ...prev,
                      done: prev.done + 1,
                      imageDone,
                      imagePlanned: imagePlannedActual,
                      textDone,
                      failures: [...failures],
                    }));
                  });
                  continue;
                }
                const response = await publish.mutateAsync({
                  items: [{ warehouseId: String(warehouseId) }],
                  accountId: durableRun.accountId,
                  shopId: durableRun.shopId,
                  confirm: true,
                  claimOnly: false,
                });
                if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                publishSubmitted += response.published.length;
                const outcome = automationPublishOutcome(response);
                if (!outcome.accepted) retainedKeys.add(target.key);
                await recordPublishMutation.mutateAsync({
                  runId, itemId,
                  status: outcome.status,
                  reason: outcome.reason,
                  result: {
                    batchId: response.batchId,
                    published: response.published,
                    failures: response.failures,
                  },
                });
                if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                setStages((prev) => ({ ...prev, [target.key]: outcome.status }));
                publishIssues += 1;
                failures.push({
                  key: target.key,
                  title: (target.title || "") + (outcome.accepted ? "（等待发布回执）"
                    : outcome.status === "failed" ? "（发布失败）" : "（发布待核对）"),
                  detailId: target.detailId,
                  reason: outcome.reason,
                });
              } catch (publishError) {
                if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                retainedKeys.add(target.key);
                const reason = apiErrorMessage(publishError);
                try {
                  await recordPublishMutation.mutateAsync({ runId, itemId, status: "needs_review", reason });
                } catch { /* 保留服务端 running 状态，页面恢复时会转成待核对 */ }
                if (scope !== executionScopeRef.current) { batchAborted = true; break; }
                setStages((previous) => ({ ...previous, [target.key]: "needs_review" }));
                publishIssues += 1;
                failures.push({
                  key: target.key,
                  title: (target.title || "") + "（发布待核对）",
                  detailId: target.detailId,
                  reason,
                });
              }
            }
          } else {
            retainedKeys.add(target.key);
            const reason = "商品处理结果缺少仓库商品 ID，无法确认发布目标。";
            try {
              await recordPublishMutation.mutateAsync({ runId, itemId, status: "needs_review", reason });
            } catch {
              // 下次打开时由恢复接口关闭未开始的发布项。
            }
            if (scope !== executionScopeRef.current) { batchAborted = true; break; }
            setStages((previous) => ({ ...previous, [target.key]: "needs_review" }));
            publishIssues += 1;
            failures.push({
              key: target.key,
              title: (target.title || "") + "（发布待核对）",
              detailId: target.detailId,
              reason,
            });
          }
        }
      } catch (error) {
        if (scope !== executionScopeRef.current) { batchAborted = true; break; }
        retainedKeys.add(target.key);
        // ## 超时 ≠ 失败（2026-12-01 根治）
        //
        // 负责人：「这20个我看自动化结果里面都已经处理完成了为什么前面
        // 还是显示报错」。查库实证：19 件的 `images.completed=True`、
        // `submitted == requested`、`draft_verified_revision == revision`
        // —— **后端的活全干完了**，但库里写的是
        // `process_status='failed'`、`reason='请求超时，请稍后重试'`、
        // `process_result={}`（空）。
        //
        // 原因：前端 `api.ts` 的 `DEFAULT_TIMEOUT_MS = 30_000`。图片翻译
        // 单张 35~50 秒、一件 9 张图 50~60 秒，30 秒必然先超时。前端一超时
        // 就 abort，走 catch → 记 failed。但后端线程没停，接着把图翻完了。
        //
        // 于是同一条数据两边矛盾：后端的图已完成，记录却是 failed。
        // 用户看到「都处理完了还报错」，随后入库又被判「未处理完成」。
        //
        // 改法：把 TIMEOUT / ABORTED 归为**结果未知（needs_review）**，
        // 不写 failed。真正失败（后端明确报错）才算 failed。
        // needs_review 的语义是「等下次刷新按后端事实校正」，与
        // 图片任务「已提交未回执」共用同一条恢复路径。
        const timedOut = isApiError(error)
          && (error.code === "TIMEOUT" || error.code === "ABORTED");
        // ## 只有「没拿到处理响应」才算结果未知（2026-12-16）
        //
        // 原来写 `processResponseReceived || timedOut`：只要 /process 返回过
        // （商品已经存好、草稿核验过），后面任何一步报错都记 needs_review。
        // 现场 12-16 的 4 件（3611899492 / 3611899451 / 3611899382 / 3611899359）
        // 就是 `finish_process` 回 409 CONFLICT（「商品没有与当前版本匹配的
        // 妙手草稿读回核验」，根因是已入仓商品 automation_result=False 查不到）
        // → 界面挂「待核对」。
        //
        // 负责人反复说过：「不要出现待核对，我是做全自动的」「要不就成功
        // 要不就失败」。后端已经明确回了错（409 / 403 / 500 …）就是确定失败；
        // 只有超时、被取消（拿不到结果）才需要按后端事实校正。
        const uncertain = timedOut;
        if (uncertain) {
          setRun((prev) => ({ ...prev, needsReview: (prev.needsReview ?? 0) + 1 }));
        } else {
          failed += 1;
          failedKeys.push(target.key);
        }
        const reason = timedOut
          ? "处理超时，后台仍在继续；刷新后按实际结果校正"
          : (processResponseReceived
            ? `${apiErrorMessage(error)}（商品已保存，仅处理记录记为失败）`
            : apiErrorMessage(error));
        const runId = persistentRunId.current;
        const itemId = persistentItems.current.get(target.key);
        if (runId && itemId) {
          try {
            await recordProcessMutation.mutateAsync({
              runId, itemId, status: uncertain ? "needs_review" : "failed", reason,
            });
          } catch { /* 遗留 running 项在下次打开时会进入待核对 */ }
          if (scope !== executionScopeRef.current) { batchAborted = true; break; }
        }
        // 留住明细：toast 三秒就没了，失败原因必须能在页面上回看
        failures.push({
          key: target.key,
          title: target.title || "",
          detailId: target.detailId,
          reason,
        });
        setStages((prev) => ({ ...prev, [target.key]: uncertain ? "needs_review" : "failed" }));
      }

      done += 1;
      // 每件完成后立即强制渲染：5 件并行时 React 会把多个 setRun 批量合并，
      // 导致进度条一直停在 0% 然后突然跳到 100%。flushSync 确保每件完成后
      // 至少渲染一次，让进度条逐件增长。
      // 注意：done/failed 等是共享闭包变量，5 个 worker 并发修改有数据竞争；
      // 用 setRun(prev => ...) 函数式更新避免读到旧值。
      flushSync(() => {
        setRun((prev) => ({
          ...prev,
          done: prev.done + 1,
          failed,
          imageDone,
          imagePlanned: imagePlannedActual,
          textDone,
          failedKeys: [...failedKeys],
          failures: [...failures],
        }));
      });
      }
    };
    // 起 parallel 个 worker，等全部结束
    await Promise.all(Array.from({ length: parallel }, () => worker()));

    if (scope !== executionScopeRef.current) return;
    if (stopRef.current) {
      setRun((prev) => ({
        ...prev, phase: "stopped", done, failed, imageDone, textDone,
        imagePlanned: imagePlannedActual,
        stage: "已停止，未发布商品和后台处理结果已保留", endedAt: Date.now(),
      }));
      toast.info(`已停止：完成 ${done} 件，成功 ${done - failed} 件`);
      return;
    }

    // 以持久化任务为准：OCR 可能尚无 ImageJob，译图 ready 也不代表妙手草稿已写回。
    let imagesRun: AutomationRunRecord | null = null;
    if (queuedImageProducts.length > 0) {
      const queuedIds = new Set(queuedImageProducts);
      const deadline = Date.now() + 8 * 60_000;
      while (Date.now() < deadline && !stopRef.current) {
        try {
          imagesRun = (await api.get<{ run: AutomationRunRecord }>(
            `/automation-runs/${encodeURIComponent(durableRun.id)}`,
          )).run;
          if (scope !== executionScopeRef.current) return;
          const imageItems = imagesRun.items.filter((item) => queuedIds.has(item.productId ?? ""));
          let ready = 0, total = 0, failedJobs = 0;
          for (const item of imageItems) {
            const images = item.processResult.images;
            if (!images) continue;
            total += images.requested;
            failedJobs += images.failed;
            const completed = images.completed === true && images.failed === 0;
            ready += completed ? images.submitted
              : images.jobs.filter((job) => job.status === "ready").length;
            setProgress((prev) => ({
              ...prev, [item.key]: {
                textDone: item.processResult.textDone === true,
                imagesDone: completed,
                imageFailures: images.failed,
              },
            }));
          }
          imageDone = ready;
          imageFailures = failedJobs;
          setRun((prev) => ({
            ...prev, imageDone: ready, imagePlanned: total, imageFailed: failedJobs,
            ...(total > 0 ? { stage: `处理图片并核验草稿 ${ready}/${total}` } : {}),
          }));
          if (imageItems.length === queuedIds.size
            && imageItems.every((item) => item.processResult.images?.completed === true)) break;
        } catch { /* 单次查询失败保留待核对状态，下轮再试。 */ }
        if (scope !== executionScopeRef.current) return;
        await new Promise((resolve) => setTimeout(resolve, 4000));
      }
      if (scope !== executionScopeRef.current) return;
      void queryClient.invalidateQueries({ queryKey: queryKeys.automationRuns.all });
      if (stopRef.current) {
        setRun((prev) => ({ ...prev, phase: "stopped", stage: "已停止，后台图片结果会保留", endedAt: Date.now() }));
        return;
      }
      const imageItems = imagesRun?.items.filter((item) => queuedIds.has(item.productId ?? "")) ?? [];
      const readyKeys = new Set(imageItems.filter((item) => item.processStatus === "succeeded"
        && item.processResult.images?.completed === true
        && item.processResult.images.failed === 0).map((item) => item.key));
      for (const target of targets.filter((entry) => queuedImageKeys.has(entry.key) && !readyKeys.has(entry.key))) {
        const item = imageItems.find((candidate) => candidate.key === target.key);
        const reason = item?.processReason || item?.processResult.images?.reason
          || "图片处理或草稿核验尚未完成，结果已保留，请稍后核对后继续。";
        publishIssues += 1;
        retainedKeys.add(target.key);
        failures.push({ key: target.key, title: target.title, detailId: target.detailId, reason });
        setStages((prev) => ({ ...prev, [target.key]: "needs_review" }));
      }
      if (runSettings.publishEnabled && imagesRun) {
        const completedRun = imagesRun;
        const readyTargets = targets.filter((target) => readyKeys.has(target.key)
          && completedRun.items.some((item) => item.key === target.key
            && pendingAutomationPublishAction(item) !== null));
        if (readyTargets.length > 0) {
          await resumePublishTargets(readyTargets, imagesRun);
          if (scope !== executionScopeRef.current) return;
          const retainedAfterImages = new Set([...failedKeys, ...retainedKeys]);
          setSelection((current) => new Map([...current].filter(([key]) =>
            queuedImageKeys.has(key) || retainedAfterImages.has(key)
              || !targets.some((target) => target.key === key))));
          setRun((prev) => ({
            ...prev, total: targets.length, done, failed, imageDone, imageFailed: imageFailures,
            textDone, imagePlanned: imageItems.reduce((sum, item) => sum + (item.processResult.images?.requested ?? 0), 0),
            failures: [...failures, ...(prev.failures ?? [])],
            needsReview: failures.length + (prev.needsReview ?? 0),
            failedKeys,
          }));
          if (failures.length > 0) toast.warning(`${failures.length} 件处理未完成，请查看处理状态`);
          void queryClient.invalidateQueries({ queryKey: queryKeys.automationRuns.all });
          void queryClient.invalidateQueries({ queryKey: queryKeys.warehouse.all });
          setRun((prev) => ({
            ...prev,
            phase: "done",
            total: prev.total, done: prev.done, failed: prev.failed,
            endedAt: Date.now(),
            failures: prev.failures,
            needsReview: prev.needsReview,
            imagingComplete: true,
          }));
          return;
        }
      }
      // 图片处理完成的项（readyKeys）在无发布时不再经过其他 setStages 调用，
      // 需要在这里明确置 done，否则卡片一直显示「处理中」（2026-11-13 实测）。
      for (const target of targets.filter((entry) => queuedImageKeys.has(entry.key) && readyKeys.has(entry.key))) {
        setStages((prev) => ({ ...prev, [target.key]: "done" }));
      }
    }

    const succeeded = targets.length - failed;
    // 任务结束时主动刷新自动化历史和成品仓库的查询缓存。
    // 每件处理完的 recordProcessMutation.onSuccess 只会 invalidate automationRuns，
    // 仓库的 automation-results 列表是独立缓存，不会跟着刷新，
    // 导致「处理状态显示完成，成品仓库看不到商品」（2026-11-17 实测）。
    void queryClient.invalidateQueries({ queryKey: queryKeys.automationRuns.all });
    void queryClient.invalidateQueries({ queryKey: queryKeys.warehouse.all });
    setRun((prev) => ({
      ...prev,
      phase: "done",
      done,
      failed,
      imageDone,
      imagePlanned: imagePlannedActual,
      textDone,
      failedKeys,
      imagingComplete: true,
      stage: failures.length > 0
        ? `处理完成，${failures.length} 项需检查`
        : publishSubmitted > 0
          ? `已提交发布 ${publishSubmitted} 件，等待妙手回执`
          : "全部完成",
      endedAt: Date.now(),
    }));
    setSelection((prev) => {
      const next = new Map(prev);
      for (const target of targets) {
        if (!retainedKeys.has(target.key) && !failedKeys.includes(target.key)) next.delete(target.key);
      }
      return next;
    });

    if (imageFailures > 0) {
      toast.warning(`有 ${imageFailures} 张图片处理失败`, {
        description: "处理记录已保留，请核对失败明细后重试。",
      });
    }

    // 入库标准自动修正的批次汇总。分两类提示：
    //   · 已自动修正 —— 告知改了什么（价格+2、重量压上限、描述结构清理…）
    //   · 仍需处理   —— 修不好的（需重新采集、缺字段），必须让人知道
    const notes = standardNotesRef.current;
    if (notes.length > 0) {
      const fixed = notes.filter((note) => note.kind === "fixed");
      const blocking = notes.filter((note) => note.kind !== "fixed");
      if (fixed.length > 0) {
        const first = fixed[0];
        toast.info(`已按入库标准自动修正 ${fixed.length} 件`, {
          description: `${first.title}：${first.detail}${fixed.length > 1 ? " 等" : ""}`,
        });
      }
      if (blocking.length > 0) {
        const first = blocking[0];
        toast.warning(`${blocking.length} 件需要人工处理`, {
          description: `${first.title}：${first.detail}${blocking.length > 1 ? " 等" : ""}`,
        });
      }
      standardNotesRef.current = [];
    }

    if (failed > 0 || publishIssues > 0) {
      toast.warning(`已处理 ${succeeded} 件，${failed + publishIssues} 项需要检查`, {
        description: [
          failed > 0 ? `${failed} 件处理失败` : null,
          publishIssues > 0 ? `${publishIssues} 件发布未完成或需核对` : null,
          "失败明细保留在右侧「处理状态」面板，可筛选「失败」逐条重试",
        ]
          .filter(Boolean)
          .join("；"),
      });
    } else {
      toast.info(
        publishSubmitted > 0
          ? `已处理并提交发布 ${publishSubmitted} 件`
          : `已处理 ${succeeded} 件`,
        publishSubmitted > 0
          ? { description: "平台最终状态以发布记录回执为准。" }
          : undefined
      );
    }
  };

  const startRun = async (): Promise<void> => {
    if (startingRunRef.current) return;
    const scope = executionScopeRef.current;
    startingRunRef.current = true;
    setPreparingRun(true);
    try {
      await executeRun();
    } finally {
      if (scope === executionScopeRef.current) {
        startingRunRef.current = false;
        setPreparingRun(false);
      }
    }
  };

  const stopRun = (): void => {
    stopRef.current = true;
    specificationResolver.current?.(null);
    specificationResolver.current = null;
    setSpecificationPrompt(null);
    setRun((prev) => ({ ...prev, stage: "停止中，等待当前这件完成…" }));
  };

  /* ---------------- 弹窗 ---------------- */
  // 定价模板的两个弹窗（选用 / 编辑）互斥：同时渲染两个 Dialog 会叠层，
  // 且共用 z-[50]，前一个退场动画被卡住就永远盖不掉了。用枚举保证只有一个。
  const [templateDialog, setTemplateDialog] = useState<"none" | "pick" | "edit">("none");
  const templatesOpen = templateDialog === "pick";
  const setTemplatesOpen = (open: boolean): void => setTemplateDialog(open ? "pick" : "none");
  const hasPublishNeedsReview = savedRun?.items.some((item) =>
    ["needs_review", "running", "failed"].includes(item.publishStatus)) ?? false;
  const isResumeSelection = selection.size > 0 && [...selection.keys()].every((key) =>
    savedRun?.items.some((item) => item.key === key && pendingAutomationPublishAction(item) !== null));

  return (
    <>
      <PageHeader
        title="自动化上品"
        actions={
          <span className="flex items-center gap-2">
            {/* 账号 / 店铺切换挪到「开始处理」旁边（老版是标题右侧一组） */}
            <AccountSwitcher compact disabled={running} />
            {running ? (
              <Button variant="danger" icon={<Square />} onClick={stopRun}>
                停止
              </Button>
            ) : (
              <Button
                variant="primary"
                icon={<Play />}
                disabled={!connected || listSelectionBusy || selection.size === 0
                  || (!isResumeSelection && (!somethingEnabled || Boolean(publishConfigIssue)))
                  || preparingRun || latestRunQuery.isLoading || recoverRunMutation.isPending}
                loading={preparingRun}
                title={
                  !connected
                    ? "先连接妙手"
                    : listSelectionBusy
                      ? "采集箱正在加载，请稍后再开始"
                    : selection.size === 0
                      ? "先勾选要处理的商品"
                    : preparingRun || latestRunQuery.isLoading || recoverRunMutation.isPending
                      ? "正在准备任务或恢复上次任务"
                      : isResumeSelection
                      ? `检查图片和待确认规格后继续发布 ${selection.size} 件商品`
                      : !somethingEnabled
                        ? "文字和图片处理都关着，没有可执行的内容"
                        : publishConfigIssue
                          ? publishConfigIssue
                        : `串行处理 ${selection.size} 件商品`
                }
                onClick={() => void startRun()}
              >
                {isResumeSelection ? "继续发布选中商品" : "开始处理"}
              </Button>
            )}
          </span>
        }
      />

      {/* PageContent 外层默认 display:block，这里改成 flex 列，内层才能被撑成一屏高度 */}
      <PageContent
        width="full"
        scroll={scrollLayout}
        padding="p-4"
        className={cn(
          "flex flex-col [&>div]:flex [&>div]:min-h-0 [&>div]:flex-1 [&>div]:flex-col [&>div]:gap-3",
          scrollLayout && "[&>div]:min-h-max [&>div]:flex-none",
          scrollLayout ? "overflow-y-auto" : "overflow-hidden"
        )}
      >
        <div className="flex min-h-0 flex-1 flex-col gap-3">
          {/* 左主操作区 + 右侧固定进度列。本页不再放「连接妙手」面板：
              左侧导航已有独立板块，这里重复一份只会占掉列表高度。 */}
          <div className={cn(
            "grid min-h-0 flex-1 grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1fr)_320px] xl:grid-cols-[minmax(0,1fr)_360px] 2xl:grid-cols-[minmax(0,1fr)_400px]",
            scrollLayout && "min-h-max flex-none",
          )}>
            {/* 左：选品（弹性撑满剩余高度）+ 处理设置（自然高度，超高自己滚） */}
            <div className={cn(
              "flex min-h-0 min-w-0 flex-col gap-3 overflow-hidden max-lg:overflow-visible",
              scrollLayout && "min-h-max flex-none overflow-visible",
            )}>
              <ProductPicker
                className={cn(
                  "min-h-[300px] min-w-0 flex-1 max-lg:flex-none",
                  scrollLayout && "flex-none",
                )}
                connected={connected}
                items={visibleItems}
                total={total}
                hasMore={hasMore}
                page={page}
                pageSize={pageSize}
                loading={listQuery.isLoading}
                fetching={listQuery.isFetching}
                degraded={listQuery.data?.degraded ?? false}
                error={listQuery.error}
                visibleCount={visibleItems.length}
                filter={filter}
                selectedKeys={selectedKeys}
                stages={stages}
                progress={progress}
                disabled={running || listSelectionBusy}
                onFilterChange={(next) => {
                  setFilter(next);
                  setPage(1);
                }}
                onRefresh={() => void refetchList()}
                onRetry={() => void refetchList()}
                onPageChange={setPage}
                onPageSizeChange={(next) => {
                  setPageSize(next);
                  setPage(1);
                }}
                onToggle={toggleItem}
                onSelectVisible={selectVisible}
              />

              {/* 处理设置：自然高度，窗口矮时在卡片内滚动。
                  没有第二个「开始处理」按钮 —— 老版只有标题栏那一个。 */}
              <Card
                padding="normal"
                className="shrink-0 overflow-y-auto max-lg:max-h-none max-lg:overflow-visible"
                style={scrollLayout ? undefined : { maxHeight: "calc(100% - 312px)" }}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="flex min-w-0 items-center gap-2">
                    <CardTitle>处理设置</CardTitle>
                  </span>
                </div>

                <div className="mt-3">
                  <ProcessSettings
                    settings={settings}
                    onChange={patchSettings}
                    connected={connected}
                    onOpenTemplates={() => setTemplatesOpen(true)}
                    publishShopName={publishShopName}
                    canManageSharedAssets={canManageSharedAssets}
                    isMember={!canManageSharedAssets}
                    disabled={running}
                  />
                </div>
              </Card>
            </div>

            {/* 右：固定 320px 进度列。
                DiagnosePanel 移除 —— 用户说运行日志/诊断没用，
                失败明细已经在 ProgressPanel 里留了，诊断面板是重复信息。
                以前这里是 overflow-y-auto，内容一更新（进度百分比跳动）浏览器就会
                把滚动位置往最近的锚点拽，看起来就是「右边的栏自己在动」。
                改成 overflow-hidden + overscroll-contain，列表再变化也不动。 */}
            <div className={cn(
              "min-h-0 overflow-hidden overscroll-contain pb-1 max-lg:shrink-0 max-lg:overflow-visible",
              scrollLayout && "overflow-visible",
            )}>
              {hasPublishNeedsReview && (
                <div className="mb-2 flex justify-end">
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<RefreshCw className={cn(refreshPublishLogsMutation.isPending && "animate-spin")} />}
                    loading={refreshPublishLogsMutation.isPending}
                    disabled={running || preparingRun}
                    loadingText="刷新中"
                    onClick={() => {
                      const scope = executionScopeRef.current;
                      void (async () => {
                        try {
                          const result = await refreshPublishLogsMutation.mutateAsync();
                          if (scope !== executionScopeRef.current) return;
                          const refreshed = await latestRunQuery.refetch();
                          if (scope !== executionScopeRef.current) return;
                          const recovered = refreshed.data?.run;
                          if (recovered) {
                            hydratedRunId.current = null;
                            hydrateRun(recovered, true);
                          }
                          if (result.degraded) toast.warning("暂时无法读取妙手发布记录");
                          else if (result.updated > 0) toast.success(`已更新 ${result.updated} 条发布回执`);
                          else toast.info("暂未匹配到最终回执，商品仍需核对");
                        } catch (error) {
                          if (scope !== executionScopeRef.current) return;
                          toast.warning(apiErrorMessage(error));
                        }
                      })();
                    }}
                  >
                    刷新回执
                  </Button>
                </div>
              )}
              <ProgressPanel
                run={run}
                settings={settings}
                selectedCount={selection.size}
                visibleCount={visibleItems.length}
                publishShopName={shopsQuery.data?.shops.find((shop) => shop.shopId === currentShopId)?.name}
                recovering={recoverRunMutation.isPending || (latestRunQuery.data?.run != null && latestRunQuery.data.run.status === "running" && hydratedRunId.current !== latestRunQuery.data.run.id && !running)}
                onReset={() => {
                  // 记住这个 run id，防止 hydrateRun 在重新挂载时把它再恢复回来（包括重启软件后）
                  if (persistentRunId.current) markRunReset(persistentRunId.current);
                  const saved = latestRunQuery.data?.run;
                  if (saved) markRunReset(saved.id);
                  // 只重置进度面板，不清除商品的处理状态徽章（stages）。
                  // 用户点这个按钮只是把进度条归零，不是要抹掉哪些商品已经处理过了。
                  // localStorage 里的 stages 也保留：重启后仍能看到哪些件已完成/待核对。
                  setRun(IDLE_RUN); setProgress({});
                }}
              />
              {/* 执行历史：把「上一次怎么坏的」从常驻状态卡里挪出来，
                  状态卡只显示当前这一批的进度。每批留档，跑完自动刷新。 */}
              <RunHistoryPanel
                accountId={status?.accountId ?? null}
                shopId={null}
                running={run.phase === "running"}
              />
            </div>
          </div>
        </div>
      </PageContent>

      {/* 定价模板：这里只做选用，编辑走 PriceTemplateDialog */}
      <Dialog
        open={templatesOpen}
        onOpenChange={setTemplatesOpen}
        size="md"
        title="定价模板"
        
        footer={
          <>
            <Button variant="ghost" onClick={() => setTemplatesOpen(false)}>
              关闭
            </Button>
            {canManageSharedAssets && <Button
              variant="primary"
              icon={<Pencil />}
              onClick={() => setTemplateDialog("edit")}
            >
              编辑模板
            </Button>}
          </>
        }
      >
        {templatesQuery.isLoading && <SkeletonRows rows={3} />}

        {!templatesQuery.isLoading && templatesError && (
          <InlineError onRetry={() => void templatesQuery.refetch()}>{templatesError}</InlineError>
        )}

        {!templatesQuery.isLoading && !templatesError && templateNames.length === 0 && (
          <EmptyState
            icon={<Tag strokeWidth={1.5} />}
            title="还没有可用的定价模板"
            description={canManageSharedAssets ? "请先添加定价模板。" : "请联系老师添加定价模板。"}
            minHeight={140}
          />
        )}

        {templateNames.length > 0 && (
          <ul className="flex flex-col gap-1.5">
            {templateNames.map((name) => (
              <li key={name}>
                <button
                  type="button"
                  onClick={() => {
                    patchSettings({ priceTemplateEnabled: true, template: name });
                    setTemplatesOpen(false);
                    toast.success(`已选用定价模板「${name}」`);
                  }}
                  className="flex w-full items-center justify-between gap-2 rounded-md border border-border-subtle px-3 py-2 text-left text-[13px] transition-colors duration-fast hover:border-border-strong hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600/32"
                >
                  <span className="truncate text-fg">{name}</span>
                  {settings.template === name && settings.priceTemplateEnabled ? (
                    <Badge variant="brand" size="sm">
                      使用中
                    </Badge>
                  ) : (
                    <span className="shrink-0 text-2xs text-fg-muted">选用</span>
                  )}
                </button>
              </li>
            ))}
          </ul>
        )}

        {templatesQuery.data?.templates.some((template) => template.invalid) && (
          <p className="mt-3 text-2xs leading-4 text-warning-700">
            有模板因格式问题被跳过：
            {templatesQuery.data.templates
              .filter((template) => template.invalid)
              .map((template) => template.name)
              .join("、")}
          </p>
        )}

        {run.phase !== "idle" && (
          <p className="mt-3 text-2xs leading-4 text-fg-muted">
            上一次批次开始于{" "}
            {run.startedAt ? DATE_FORMAT.format(new Date(run.startedAt)) : "—"}
            ，共 {formatCount(run.total)} 件，失败 {formatCount(run.failed)} 件。
          </p>
        )}
      </Dialog>

      <PriceTemplateDialog
        open={canManageSharedAssets && templateDialog === "edit"}
        onOpenChange={(open) => setTemplateDialog(open ? "edit" : "none")}
      />

      <Dialog
        open={Boolean(specificationPrompt)}
        onOpenChange={(open) => { if (!open) resolveSpecificationPrompt(null); }}
        size="md"
        title="确认商品规格"
        description={specificationPrompt?.title ?? ""}
        closeOnOverlay={false}
        footer={
          <>
            <Button variant="ghost" onClick={() => resolveSpecificationPrompt(null)}>
              跳过本件
            </Button>
            <Button
              variant="primary"
              disabled={!specificationQuery.data?.product || typeof specificationQuery.data.product.revision !== "number"
                || specificationQuery.isFetching || specificationQuery.isError}
              onClick={() => {
                const product = specificationQuery.data?.product;
                if (!product || typeof product.revision !== "number") return;
                resolveSpecificationPrompt({
                  confirmedProductId: String(product.id),
                  confirmedRevision: product.revision,
                });
              }}
            >
              确认当前版本并继续
            </Button>
          </>
        }
      >
        {specificationQuery.isLoading && <SkeletonRows rows={3} />}
        {specificationQuery.isError && (
          <InlineError onRetry={() => void specificationQuery.refetch()}>
            {apiErrorMessage(specificationQuery.error)}
          </InlineError>
        )}
        {specificationPrompt?.stale && (
          <p className="mb-3 rounded-md bg-warning-50 px-3 py-2 text-xs leading-5 text-warning-700">
            商品在确认前发生变化，已重新读取当前版本，请再次核对。
          </p>
        )}
        {specificationQuery.data && (() => {
          const product = specificationQuery.data.product;
          const payload = product.payload ?? {};
          const reasons = (product.qualityReviewReasons ?? []).map((reason) => QUALITY_REASON_LABELS[reason] ?? reason);
          return (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-2">
                <Badge variant={product.qualityReviewStatus === "verified" ? "success" : "warning"}>
                  {product.qualityReviewStatus === "verified" ? "当前版本已核验" : "规格待核验"}
                </Badge>
                <span className="text-xs text-fg-muted">当前版本 v{product.revision ?? "未知"}</span>
              </div>
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 rounded-md border border-border-subtle bg-surface-muted p-3 text-sm">
                <dt className="text-fg-muted">商品重量</dt>
                <dd className="text-fg">{measureLabel(payload.weight, "kg")}</dd>
                <dt className="text-fg-muted">包裹尺寸</dt>
                <dd className="text-fg">
                  {[payload.packageLength, payload.packageWidth, payload.packageHeight]
                    .map((value) => measureLabel(value, "cm")).join(" × ")}
                </dd>
                {reasons.length > 0 && <>
                  <dt className="text-fg-muted">待核验项</dt>
                  <dd className="text-warning-700">{reasons.join("、")}</dd>
                </>}
              </dl>
              <p className="text-xs leading-5 text-fg-muted">
                请根据商品资料核对重量和包裹尺寸。确认只对上方显示的当前版本生效，不会修改规格数据；跳过后该商品仍留在待发布队列。
              </p>
            </div>
          );
        })()}
      </Dialog>
    </>
  );
}

export default AutomationPage;
