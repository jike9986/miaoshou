import { useState } from "react";
import { useMutation, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { api, apiErrorMessage } from "@/lib/api";
import { queryKeys } from "@/lib/queryKeys";
import { formatDate } from "@/lib/utils";
import type {
  Batch,
  BatchDetailResponse,
  BatchListResponse,
  PublishJobRetryResponse,
} from "@/lib/types";
import { Badge, Button, Card, ErrorState, Progress } from "@/components/ui";
import { useRefreshPublishLogs } from "@/lib/queries";
import { toast } from "@/components/ui/toast";
import { claimEta, claimEtaText, claimStageHint } from "@/features/warehouse/claimEta";
import {
  batchErrorAdvice,
  batchErrorTone,
  displayableBatchErrors,
  normalizeBatchError,
} from "@/features/warehouse/batchErrors";

const labels: Record<string, string> = {
  pending: "待开始", running: "进行中", done: "已完成", failed: "失败",
  ok: "已导入采集箱", skipped: "已跳过", stopped: "已停止", paused: "已暂停",
  processing: "等待平台确认",
};

/** 发布任务的逐件状态用发布口径说人话：ok 不是「已导入采集箱」。 */
const publishLabels: Record<string, string> = {
  pending: "待发布", running: "正在发布", ok: "已提交",
  failed: "发布失败", skipped: "已跳过",
};

const stageLabels: Record<string, string> = {
  saving: "\u6b63\u5728\u5199\u5165\u5546\u54c1",
  saved: "\u5546\u54c1\u5185\u5bb9\u5df2\u4fdd\u5b58\uff0c\u6b63\u5728\u786e\u8ba4\u91c7\u96c6\u7bb1",
  copying: "正在批量复制采集箱载体",
  // 复制阶段的逐件事件（2026-11-30 加）：这是「0% 那五分钟」里唯一在涨的东西，
  // 不给它文案就会落到兜底的「正在处理当前组」，看不出在建空草稿。
  carrier_created: "正在建空草稿并逐件写入商品",
  copy_deferred: "某件复制遇到上游抖动，已排到本组末尾重试",
  copy_retry_round: "正在重试本组没建成的空草稿",
  source_override: "正在对齐这件的 1688 货源链接",
  reuse: "正在准备可复用的采集箱载体",
  collect: "正在获取采集箱载体",
  collected: "载体已采集，等待上游确认",
  waiting: "正在等待载体采集完成",
  link_failed: "货源链接采集失败",
  collect_failed: "载体采集未完成",
  // 永久错误（账号没授权采集源等）：整批停下等人处理，不是「在处理」。
  blocked: "已暂停：需要先在妙手后台处理账号授权",
  // 用户点了「暂停」：当前这件写完就停（2026-12-15）
  pausing: "正在暂停：当前这件写完就停",
  paused: "已暂停",
  claim: "正在准备商品导入",
  warehouse: "正在准备目标店铺商品仓",
  fill: "正在写入并读回核验商品",
  // 单件遇妙手抖动（RemoteProtocolError / 连不上）：原地重试同一件（2026-12-26）。
  // 不显示这句的话，重试那 20 秒界面停在上一件，看着像卡住。
  fill_retry: "某件遇到妙手抖动，正在重试这一件",
  verified: "当前组已完成读回核验",
  verify_failed: "当前组有商品未通过读回核验",
};

export function ClaimJobsPanel({ accountId, operatorId, list, focusJobId }: {
  accountId: string | null;
  operatorId: string | null;
  list: UseQueryResult<BatchListResponse>;
  focusJobId: string | null;
}) {
  const [expanded, setExpanded] = useState<string | null>(focusJobId);
  const refreshLogs = useRefreshPublishLogs();
  const queryClient = useQueryClient();

  // 删除任务记录：只删本地批次台账，妙手侧已发出的商品不受影响。
  // 用任务自己的账号（列表现在是跨账号的，见 detailAccountId 那段注释）。
  const removeJob = useMutation({
    mutationFn: (params: { batchId: string; accountId: string }) =>
      api.del<{ deleted: number }>(
        "/claim-jobs/" + encodeURIComponent(params.batchId),
        undefined,
        { query: { accountId: params.accountId } },
      ),
    onSuccess: () => {
      toast.success("任务记录已删除");
      void queryClient.invalidateQueries({ queryKey: queryKeys.claimJobs.all });
      void list.refetch();
    },
    onError: (error: Error) => {
      toast.error("删除失败", { description: apiErrorMessage(error) });
    },
  });

  /**
   * 明细里哪些行不该显示（负责人 2026-11-23）。
   *
   * 认领/处理任务的逐件记录，在商品还没确定落到哪个店铺时 detailId 只是
   * 仓库侧的数字 ID（例如 `520`）。这些行展示出来就是「仓库商品 520 · 进行中」
   * 一长串 —— 既看不出是哪件商品，也没有可操作的信息，只是把列表撑长。
   * 真正的店铺商品 ID 是「店铺:商品」形式，那种才显示。
   *
   * 注意只过滤**展示**：任务进度和统计仍然按全部条目算，
   * 否则「已处理 4/9」会和明细条数对不上，看着像丢数据。
   */
  const isDisplayableItem = (item: { detailId: string | null; status: string }): boolean => {
    const id = String(item.detailId ?? "").trim();
    if (!id) return false;
    // 纯数字 = 还没绑定到店铺的仓库侧 ID
    if (/^\d+$/.test(id)) return false;
    return true;
  };

  // 发布任务的 detailId 是「店铺:商品」，展示时拆开，让人看得出发到哪个店。
  const renderDetailLabel = (detailId: string): string => {
    const separator = detailId.indexOf(":");
    if (separator <= 0) return "仓库商品 " + detailId;
    return "店铺 " + detailId.slice(0, separator) + " · 商品 "
      + detailId.slice(separator + 1);
  };

  // 单店重试：只重跑失败的店铺 / 失败的商品，已成功的一件都不碰。
  //
  // 为什么不能「整批重发」（负责人 2026-11-19）：发布不可撤销。
  // 5 个店发 10 件、1 个店失败时整批重发，会把另外 4 个店已经发出去的
  // 40 件再发一遍，等于凭空多建 40 件商品。
  // 「继续」中断的认领任务：后端只重新排队没跑过的商品，
  // 结果未知的那部分（可能已建出草稿）不会被带上，需要人工核对。
  const continueJob = useMutation({
    mutationFn: (params: { batchId: string; accountId: string; remaining: number }) =>
      api.post<{ batch: Batch; skipped: number }>(
        `/claim-jobs/${encodeURIComponent(params.batchId)}/continue`,
        {},
        { query: { accountId: params.accountId }, timeoutMs: 60_000 },
      ),
    onSuccess: (data, params) => {
      const skipped = data.skipped ?? 0;
      toast.success(`已继续未完成的 ${params.remaining} 件`, {
        description: skipped > 0
          ? `另有 ${skipped} 件结果未知，未自动重跑 —— 请先到采集箱核对，避免重复建草稿`
          : undefined,
        duration: 8000,
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.claimJobs.all });
      void list.refetch();
    },
    onError: (error: Error) => {
      toast.error("继续失败", { description: apiErrorMessage(error) });
    },
  });

  // 暂停一个正在跑的认领任务：写完当前这件就收手，剩下的留在「待处理」，
  // 之后用「继续未完成」接着跑（见 claim_job_service.pause_job）。
  const pauseJob = useMutation({
    mutationFn: (params: { batchId: string; accountId: string }) =>
      api.post<{ batch: Batch; message?: string }>(
        `/claim-jobs/${encodeURIComponent(params.batchId)}/pause`,
        {},
        { query: { accountId: params.accountId }, timeoutMs: 30_000 },
      ),
    onSuccess: (data) => {
      toast.success(data.message || "已请求暂停，当前这件写完就停", { duration: 6000 });
      void queryClient.invalidateQueries({ queryKey: queryKeys.claimJobs.all });
      void list.refetch();
      if (expanded) void detail.refetch();
    },
    onError: (error: Error) => {
      toast.error("暂停失败", { description: apiErrorMessage(error) });
    },
  });

  const retryJob = useMutation({
    mutationFn: (params: { batchId: string; accountId: string }) =>
      api.post<PublishJobRetryResponse>(
        `/publish-jobs/${encodeURIComponent(params.batchId)}/retry`,
        {},
        { query: { accountId: params.accountId }, timeoutMs: 30_000 },
      ),
    onSuccess: (data) => {
      toast.success(data.message || "已提交重试", {
        description: data.shops.length > 0
          ? `店铺 ${data.shops.join("、")} 正在后台重发，进度看下方进度条`
          : undefined,
        duration: 8000,
      });
      void list.refetch();
      void detail.refetch();
    },
    onError: (error: Error) => {
      toast.error("重试失败", { description: apiErrorMessage(error) });
    },
  });
  // 明细/删除/重试都要用**该任务自己的账号**，不能用界面上当前选中的账号。
  //
  // 2026-12-04：批次列表改成「该操作者的全部任务」之后（一个发布动作会按
  // 商品所属账号拆成多个任务），沿用当前选中的 accountId 去查明细，
  // 对别的账号的任务就会 404。这里按 job.accountId 回退。
  const expandedJob = list.data?.items.find((row) => row.id === expanded);
  const detailAccountId = expandedJob?.accountId ?? accountId;
  const detail = useQuery({
    queryKey: queryKeys.claimJobs.detail(operatorId, detailAccountId, expanded ?? "none"),
    queryFn: () => api.get<BatchDetailResponse>(
      `/claim-jobs/${encodeURIComponent(expanded!)}`,
      { query: { accountId: detailAccountId } }),
    enabled: Boolean(detailAccountId && expanded),
    refetchOnMount: "always",
    refetchInterval: (query) => ["pending", "running"].includes(query.state.data?.batch.status ?? "") ? 3000 : false,
  });

  return (
    <section className="mb-5 mt-4 space-y-3">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-medium text-fg">认领到采集箱</h2>
        <Button
          size="sm"
          variant="secondary"
          icon={<RefreshCw className="size-3.5" />}
          loading={list.isFetching || refreshLogs.isPending}
          onClick={() => {
            void list.refetch();
            if (expanded) void detail.refetch();
            // 有 processing 发布批次时，同时刷新平台回执
            const hasProcessing = list.data?.items.some(
              (job) => job.status === "processing" && job.id.startsWith("pub_")
            );
            if (hasProcessing) {
              refreshLogs.mutate(undefined, {
                onSuccess: (data) => {
                  if (data.updated > 0) {
                    toast.success(`已更新 ${data.updated} 条发布回执`);
                    void list.refetch();
                  }
                },
                onError: () => {/* 静默失败，不干扰刷新 */},
              });
            }
          }}
        >刷新任务</Button>
      </div>
      {/* 列表现在是跨账号的任务台账，不再要求先选账号才能看 */}
      {list.isLoading && <p className="text-sm text-fg-muted">正在加载任务…</p>}
      {list.isError && <ErrorState title="任务加载失败" description={apiErrorMessage(list.error)} onRetry={() => void list.refetch()} />}
      {list.data?.items.length === 0 && <p className="text-sm text-fg-muted">当前妙手账号暂无认领任务。选中仓库商品后，点击认领即可在这里查看进度。</p>}
      {list.data?.items.map((job) => {
        const total = job.detailIds.length;
        const active = job.status === "pending" || job.status === "running";
        const progress = job.settings.progress;
        // 发布任务和认领任务是两套口径，混着算会得出「已处理 50/10」这种数字：
        //   · 认领按「组」推进（offset + processed）；
        //   · 发布按「店铺 × 商品」推进，currentIndex 是店铺序号，不是件数。
        const isPublishJob = job.settings.kind === "publish_job";
        const publishAttempted = isPublishJob
          ? (progress?.attempted ?? total)
          : total;
        const progressDone = isPublishJob
          ? job.results.length
          : active && typeof progress?.processed === "number"
            ? (progress.offset ?? 0) + progress.processed
            : job.currentIndex;
        const done = Math.min(publishAttempted, progressDone);
        // 认领任务的百分比 / 速度 / 预计剩余（发布任务走另一套，不算 ETA）。
        //
        // 单独算的原因见 claimEta.ts：认领分「复制空草稿」和「逐件写入」两个
        // 阶段，原来的进度只认 processed，于是复制期间一律 0%（负责人
        // 2026-11-30：「一直是0其实很慢，已经五分钟了还是显示这个」）。
        const eta = isPublishJob
          ? null
          : claimEta({
              progress,
              total,
              currentIndex: job.currentIndex,
              active,
            });
        const completedSuccesses = job.results.filter((row) => row.status === "ok").length;
        const completedFailures = job.results.filter((row) => row.status === "failed").length;
        const isPublishProcessing = job.status === "processing" && job.id.startsWith("pub_");
        // 发布已提交等待平台回执时，所有 processing 结果都算"已提交"
        const submittedCount = isPublishProcessing
          ? job.results.filter((row) => row.status === "processing").length
          : 0;
        const succeeded = completedSuccesses + (active ? progress?.verified ?? 0 : 0);
        const failed = completedFailures + (active ? progress?.failed ?? 0 : 0);
        const pending = Math.max(0, publishAttempted - done);
        const failureMessage = job.results.find((row) => row.status === "failed")?.message;
        // 有失败件且任务已结束 → 可以只重试失败的那部分。
        // 在跑的不给按钮（后端也会 409），全部成功的不给按钮（后端会 400）。
        const canRetry = !active && completedFailures > 0;
        // 认领任务中断后能「继续」：只重新排队**还没处理过**的商品。
        // （负责人 2026-12-04：「这种中断的怎么继续没有继续按键吗」）
        // 结果未知的那部分不带（上游可能已经建出草稿，重认领会重复），
        // 所以按钮上标出「剩余 N 件」，N = total - 已结束的件数。
        const pendingItems = Math.max(0, total - done);
        const canContinue = !active && !isPublishJob && pendingItems > 0;
        const failedShopIds = Array.from(new Set(
          job.results
            .filter((row) => row.status === "failed")
            .map((row) => row.shopId || String(row.detailId).split(":")[0])
            .filter(Boolean),
        ));
        // 显示「账号 / 店铺名」，只有数字对不上号（负责人 2026-12-04：
        // 「这种都不知道是发到哪个账号的哪个店铺不能显示吗」）。
        // 后端补了 accountName / shopNames；老后端没这两个字段时退回数字。
        // 店铺名后面带国家（2026-12-26 负责人：「批次上面的店铺名字后面加上
        // 对应的国家」）。同一个账号下会挂多个站点的店铺（马来西亚 / 泰国 …），
        // 只写名字分不清货发到哪。后端 `shopSiteNames` 是 `{shopId: 国家}`。
        const shopIds = String(job.shopId ?? "")
          .split(",")
          .map((value) => value.trim())
          .filter(Boolean);
        const shopLabelFor = (ids: string[]): string =>
          ids
            .map((id) => {
              const index = shopIds.indexOf(id);
              const name = job.shopNames?.[index] ?? id;
              const country = job.shopSiteNames?.[id] ?? "";
              return country ? `${name}（${country}）` : name;
            })
            .join("、");
        const namedShops = shopLabelFor(shopIds) || job.shopId;
        const shopLabel = isPublishJob && failedShopIds.length > 0
          ? `店铺 ${shopLabelFor(failedShopIds) || failedShopIds.join("、")}`
          : `店铺 ${namedShops}`;
        const accountLabel = job.accountName || "";
        // 卡片上要显示的所有错误（见下面渲染处的说明）。
        // 顺序：永久错误（去后台就能修）在最前，其余按后端写入顺序。
        const serverErrors = displayableBatchErrors(job.errors);
        const progressReason = active && progress?.permanent
          ? normalizeBatchError({
              kind: "permanent",
              needAuth: progress.needAuth,
              channel: progress.channel,
              message: progress.reason || "妙手账号授权异常，任务已暂停",
              action: progress.action,
              at: 0,
            })
          : null;
        const visibleErrors = [
          ...serverErrors,
          ...(progressReason ? [progressReason] : []),
        ];
        return (
          <Card key={job.id} className="p-4">
            <div className="flex flex-wrap items-center gap-3 text-sm">
              <Badge variant={job.status === "done" ? "success" : job.status === "failed" ? "danger" : job.status === "processing" ? "warning" : "info"}>{job.status === "failed" && succeeded > 0 ? "部分失败" : labels[job.status] ?? job.status}</Badge>
              <span>{accountLabel ? `${accountLabel} / ` : ""}{shopLabel}</span>
              <span className="text-fg-muted">{formatDate(job.createdAt)}</span>
              <div className="ml-auto flex items-center gap-1">
                {/* 暂停（2026-12-15）：写完当前这件就收手，批次变成「已暂停」，
                    剩下的用「继续未完成」接着跑。发布任务不走这套，不给按钮。 */}
                {active && !isPublishJob && (
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={pauseJob.isPending
                      && pauseJob.variables?.batchId === job.id}
                    onClick={() => pauseJob.mutate({
                      batchId: job.id,
                      accountId: job.accountId ?? accountId ?? "",
                    })}
                  >暂停</Button>
                )}
                {/* 单店重试：只重跑失败的店铺 / 失败的商品，已成功的一件都不碰。
                    整批重发会把已经发成功的店铺再发一遍（发布不可撤销）。 */}
                {canContinue && (
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={continueJob.isPending
                      && continueJob.variables?.batchId === job.id}
                    onClick={() => continueJob.mutate({
                      batchId: job.id,
                      accountId: job.accountId ?? accountId ?? "",
                      remaining: pendingItems,
                    })}
                  >继续未完成（{pendingItems} 件）</Button>
                )}
                {canRetry && isPublishJob && (
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={retryJob.isPending
                      && retryJob.variables?.batchId === job.id}
                    onClick={() => retryJob.mutate({
                      batchId: job.id,
                      accountId: job.accountId ?? accountId ?? "",
                    })}
                  >重试失败店铺</Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  aria-expanded={expanded === job.id}
                  aria-controls={`claim-job-${job.id}`}
                  onClick={() => setExpanded(expanded === job.id ? null : job.id)}
                >{expanded === job.id ? "收起明细" : "查看明细"}</Button>
                {/* 只有已结束的任务能删：在跑的任务删掉会让后台线程写到一半没行可写。 */}
                {!active && (
                  <Button
                    size="sm"
                    variant="ghost"
                    className="text-danger-600 hover:text-danger-700"
                    loading={removeJob.isPending
                      && removeJob.variables?.batchId === job.id}
                    onClick={() => {
                      if (window.confirm("删除这条任务记录？（只删本地台账，妙手侧商品不受影响）")) {
                        // 用任务自己的账号：列表现在跨账号，不能用当前选中账号
                        removeJob.mutate({
                          batchId: job.id,
                          accountId: job.accountId ?? accountId ?? "",
                        });
                      }
                    }}
                  >删除</Button>
                )}
              </div>
            </div>
            {/*
              2026-11-25 负责人：「这种认领的时候这些东西太多了能不能精简一点」。

              原来一张卡片里有四行数字，全在说同一件事：
                ① 进度条自带「已处理 0 / 1 件」+ 0%
                ② 下面一行「成功 0 件 · 失败 0 件 · 待处理 1 件」
                ③ 再一行「正在写入商品（第 1–1 件）· 本组已处理 0/1 ·
                    成功 0 件 · 失败 0 件 · 当前商品 586」

              现在只保留：
                · 进度条（只显示百分比，不再重复「已处理 X/Y」）
                · 一行汇总「3 / 10 件 · 成功 2 · 失败 1」
                · 在跑时一行状态（只留阶段名和当前商品，不再重复成功/失败）
            */}
            <Progress
              className="mt-2.5"
              value={isPublishJob
                ? (publishAttempted ? Math.round(done * 100 / publishAttempted) : 0)
                : (eta?.percent ?? 0)}
              tone={job.status === "failed" ? "danger" : job.status === "done" ? "success" : "brand"}
              showValue
            />
            <p className="mt-1.5 text-xs text-fg-secondary" role="status">
              {isPublishProcessing ? (
                <>已提交 <span className="num">{submittedCount}</span> 件，等待平台回执（点「刷新任务」获取最新结果）</>
              ) : (
                <>
                  <span className="num">{done}</span> / <span className="num">{publishAttempted}</span> 件
                  {succeeded > 0 && <> · 成功 <span className="num">{succeeded}</span></>}
                  {failed > 0 && <> · <span className="text-danger-700">失败 <span className="num">{failed}</span></span></>}
                  {pending > 0 && active && <> · 待处理 <span className="num">{pending}</span></>}
                </>
              )}
            </p>
            {active && isPublishJob && (
              <p className="mt-1 text-xs text-fg-muted" role="status">
                正在发布第 {Math.max(1, progress?.shopIndex ?? 0)} / {progress?.shopTotal ?? 1} 个店铺
                ，单店约 30~60 秒
              </p>
            )}
            {/* 认领的预计剩余：算得出来就说还剩多久，算不出来就说在等什么。
                绝不只留一个 0% —— 用户没法判断是卡死还是慢。 */}
            {active && !isPublishJob && eta && eta.total > 0 && (
              <p className="mt-1 text-xs text-fg-secondary" role="status">
                {claimEtaText(eta)}
              </p>
            )}
            {active && !isPublishJob && progress ? (
              <p className="mt-1 text-xs text-fg-muted" role="status">
                {stageLabels[progress.stage] ?? "正在处理当前组"}
                {(progress.groupSize ?? 0) > 0 && `（第 ${(progress.offset ?? 0) + 1}–${Math.min(total, (progress.offset ?? 0) + (progress.groupSize ?? 0))} 件）`}
                {progress.warehouseId && ` · 当前商品 ${progress.warehouseId}`}
              </p>
            ) : active && done === 0 && !isPublishJob && <p className="mt-1 text-xs text-fg-muted">正在准备并导入商品，进度会在每批完成后更新。</p>}
            {/* 采集/准备阶段的存活信号（2026-12-01）：
                那次两个批次卡在「复制载体」十几分钟，界面上只有一句
                「正在批量复制采集箱载体」，负责人问「其他的要等这个弄完吗」——
                看不出是在跑还是死了。这里把「第几次尝试 / 已用多久」摊开。 */}
            {active && !isPublishJob && (() => {
              const hint = claimStageHint(progress);
              return hint ? (
                <p className="mt-1 text-xs text-fg-muted" role="status">{hint}</p>
              ) : null;
            })()}
            {job.status === "failed" && (
              <p className="mt-2 break-words text-sm text-danger-700">
                {failureMessage || "任务未全部完成，请展开明细查看结果。"}
                {isPublishJob
                  ? " 点「重试失败店铺」只重发失败的店铺和商品，已发成功的不会重发。"
                  : " 请先核对采集箱，确认后再处理未成功的商品。"}
              </p>
            )}
            {/*
              各种报错都要直接显示在卡片上（2026-12-08 负责人：
              「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」）。

              原来只有 `status === "failed"` 时才显示 `results` 里第一条失败件的
              message —— 账号级问题（妙手账号没授权「阿里1688」采集源）完全看不到，
              得点「查看明细」逐件翻。

              现在三个来源合并显示、按严重度排序：
                · `job.errors`         —— 后端写的结构化批次级原因（授权/中断/失败）
                · `job.settings.progress.reason` —— 永久错误发生时正在做的事
                · 逐件失败 message     —— 兜底，保证「有失败就一定有话」
            */}
            {visibleErrors.length > 0 && (
              <div className="mt-2 space-y-1.5" role="alert">
                {visibleErrors.slice(0, 3).map((error) => (
                  <div
                    key={error.key}
                    className={
                      batchErrorTone(error) === "auth"
                        ? "rounded border border-warning-500 bg-warning-50 px-2.5 py-2 text-xs text-warning-700"
                        : batchErrorTone(error) === "warning"
                          ? "rounded border border-warning-500 bg-warning-50 px-2.5 py-2 text-xs text-warning-700"
                          : "rounded border border-danger-500 bg-danger-50 px-2.5 py-2 text-xs text-danger-700"
                    }
                  >
                    <p className="break-words font-medium">{error.message}</p>
                    {error.action && (
                      <p className="mt-0.5 break-words">{error.action}</p>
                    )}
                    {batchErrorAdvice(error) && (
                      <p className="mt-0.5 break-words text-fg-muted">
                        {batchErrorAdvice(error)}
                      </p>
                    )}
                  </div>
                ))}
                {visibleErrors.length > 3 && (
                  <p className="text-xs text-fg-muted">
                    另有 {visibleErrors.length - 3} 条原因，展开明细可逐条查看。
                  </p>
                )}
              </div>
            )}
            {expanded === job.id && (
              <div id={`claim-job-${job.id}`} className="mt-3 max-h-64 overflow-auto text-sm">
                {detail.isLoading && <p>正在加载明细…</p>}
                {detail.isError && (
                  <div className="flex items-center gap-2 text-danger-700" role="alert">
                    <p>{apiErrorMessage(detail.error)}</p>
                    <Button size="sm" variant="ghost" onClick={() => void detail.refetch()}>重试明细</Button>
                  </div>
                )}
                {detail.data?.items.filter(isDisplayableItem).map((item) => (
                  <div key={item.id} className="flex flex-wrap gap-x-3 gap-y-1 border-t border-border-subtle py-2">
                    <span className="min-w-0 flex-1 break-all">{renderDetailLabel(item.detailId)}</span>
                    <span className="shrink-0">
                      {isPublishJob
                        ? (publishLabels[item.status] ?? item.status)
                        : (labels[item.status] ?? item.status)}
                      {item.attempt > 1 && (
                        <span className="ml-1 text-fg-muted">（第 {item.attempt} 次）</span>
                      )}
                    </span>
                    {item.message && <span className="w-full break-words text-fg-muted">{item.message}</span>}
                  </div>
                ))}
              </div>
            )}
          </Card>
        );
      })}
    </section>
  );
}
