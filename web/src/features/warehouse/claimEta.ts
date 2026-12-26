// 认领任务的进度换算：百分比、速度、预计剩余。
//
// ## 为什么单独一个文件（2026-11-30）
//
// 负责人：「这个认领的时候最好有对应的预计时间啊什么的，因为一直是 0
// 其实很慢，已经五分钟了还是显示这个」。
//
// ## 2026-11-30 第二版：速度不能含首件开销
//
// 第一版用 `已用时间 / 已完成件数`。上线后负责人立刻看出问题：
// 「12.0 秒/件 15.0 秒/件 为什么这么慢波动这么大不能快一点吗」。
//
// 真实数据（从 server.log 按「每件完成」标记切批次，8 个批次）：
//
//   件数   均速    第1件   第2件   稳态(2件后)
//   268   3.8s   14.0s   4.0s    3.8s
//    59   4.1s    3.0s   3.0s    4.1s
//   123   4.7s    9.0s   8.0s    4.6s
//   576   4.0s    6.0s   6.0s    4.0s
//    58   3.0s    3.0s   4.0s    2.9s
//   199   3.7s   20.0s  15.0s    3.6s
//   228   4.2s   16.0s   6.0s    4.1s
//   142   5.8s   11.0s   9.0s    5.7s
//
// 稳态是 3.6~5.8 秒/件，不是 12~15。首件要额外做建仓查询、类目树、
// 类目元数据（整批只做一次），所以首件 14~26 秒。第一版把这笔开销
// 永久摊进分母，估出来的速度只会越来越慢、永远回不到真实值。
//
// 第二版口径：
//   · 速度只用**第 2 件之后**的样本，显式扣掉首件预热；
//   · `startedAt` 是每组的起点，`processed` 也是组内口径 —— 两者同源；
//   · 跨组展示时用「本组速度 × 整批剩余件数」，不混用跨组累计量。
//
// 纯函数、不依赖 DOM：可以直接 node --test。

/** 认领任务进度（后端 Batch.settings.progress 的子集）。 */
export interface ClaimProgressLike {
  stage?: string;
  offset?: number;
  total?: number;
  groupSize?: number;
  processed?: number;
  verified?: number;
  failed?: number;
  created?: number;
  /**
   * 本组开始的时刻（秒级 epoch）。每组重置。
   *
   * 必须与 `processed`（组内口径）配对使用 —— 不要拿它去除以跨组累计的
   * `offset + processed`，那样算出来的速度没有意义。
   */
  groupStartedAt?: number;
  /** 采集阶段存活信号（2026-12-01）：已建出多少 / 还缺多少 / 第几次 / 共几次 / 已用秒数 */
  built?: number;
  need?: number;
  attempt?: number;
  rounds?: number;
  elapsed?: number;
  warehouseId?: string;
}

/** 至少完成这么多件才给速度/预计时间，少了没意义。 */
const MIN_SAMPLES_FOR_ESTIMATE = 3;
/** 低于这个速度就认为撞上抖动，不拿它推算剩余（会把预估拉到几小时）。 */
const MAX_SECONDS_PER_ITEM = 120;
/**
 * 首件要额外做建仓查询、类目树、类目元数据，整批只做一次。
 * 实测首件 14~26 秒，稳态 3.6~5.8 秒 —— 算速度时把这笔一次性开销扣掉。
 */
const FIRST_ITEM_WARMUP_SECONDS = 8;

export interface ClaimEtaInput {
  progress: ClaimProgressLike | undefined;
  /** 任务总件数（Batch.detailIds.length） */
  total: number;
  /** 任务结束时的推进指针（完成态用它算总量） */
  currentIndex: number;
  /** 任务是否还在跑 */
  active: boolean;
  /** 现在（毫秒）；测试可注入 */
  now?: number;
}

export interface ClaimEta {
  /** 整批已处理件数（跨组累计） */
  done: number;
  /** 整批总件数 */
  total: number;
  /** 百分比 0~100（完成态直接 100） */
  percent: number;
  /** 本组已建出的空草稿数（复制阶段） */
  created: number;
  building: boolean;
  /** 秒/件（已扣掉首件预热）；样本不足或速度异常时为 null */
  secondsPerItem: number | null;
  /** 预计剩余秒数；算不出来为 null */
  remainingSeconds: number | null;
}

function asNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

export function claimEta({
  progress, total, currentIndex, active, now,
}: ClaimEtaInput): ClaimEta {
  const at = now ?? Date.now();
  const safeTotal = Math.max(0, Math.floor(total || 0));
  const offset = Math.max(0, asNumber(progress?.offset) ?? 0);
  const processed = Math.max(0, asNumber(progress?.processed) ?? 0);
  const created = Math.max(0, asNumber(progress?.created) ?? 0);

  // 完成态：后端把 current_index 推到末尾，processed 会被重置成组内口径，
  // 不能参与计算（否则收尾瞬间进度条会往回跳）。
  if (!active) {
    const done = Math.min(safeTotal, Math.max(currentIndex, offset + processed));
    return {
      done,
      total: safeTotal,
      percent: safeTotal > 0 && done >= safeTotal ? 100
        : safeTotal > 0 ? Math.round(done * 100 / safeTotal) : 0,
      created: 0,
      building: false,
      secondsPerItem: null,
      remainingSeconds: 0,
    };
  }

  const done = Math.min(safeTotal, offset + processed);
  const percent = safeTotal > 0 ? Math.min(99, Math.round(done * 100 / safeTotal)) : 0;

  // 复制阶段：一件都没写进去，但草稿在往外冒。
  // 这时候百分比必须靠 created 顶上，否则用户看到的就是「0% 五分钟」。
  const building = processed === 0 && created > 0;

  // 速度：只用**本组**的样本（groupStartedAt 与 processed 同源），
  // 并扣掉首件的一次性开销。
  //
  // 为什么必须扣：首件 14~26 秒 vs 稳态 4 秒 —— 不扣的话前 10 件
  // 会算出 12~15 秒/件，负责人正是在那个窗口截的图。
  const startedAt = asNumber(progress?.groupStartedAt);
  let secondsPerItem: number | null = null;
  if (processed >= MIN_SAMPLES_FOR_ESTIMATE && startedAt) {
    const elapsed = at / 1000 - startedAt;
    // processed 件里第一件含预热，扣掉后再摊到剩下的件数上
    const steadySeconds = elapsed - FIRST_ITEM_WARMUP_SECONDS;
    const steadyItems = processed - 1;
    if (steadySeconds > 0 && steadyItems > 0) {
      const per = steadySeconds / steadyItems;
      if (per > 0 && per <= MAX_SECONDS_PER_ITEM) secondsPerItem = per;
    }
  }

  const remaining = Math.max(0, safeTotal - done);
  const remainingSeconds = secondsPerItem !== null
    ? Math.round(secondsPerItem * remaining)
    : null;

  return {
    done,
    total: safeTotal,
    percent,
    created,
    building,
    secondsPerItem,
    remainingSeconds,
  };
}

/** 把秒数说成人话：「约 2 分 30 秒」「约 1 小时 5 分」。 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "";
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total} 秒`;
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes < 60) return rest > 0 ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`;
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  return restMinutes > 0 ? `${hours} 小时 ${restMinutes} 分` : `${hours} 小时`;
}

/** 进度条下方那句「还要多久」：算不出来时说清为什么，不要留空。 */
export function claimEtaText(eta: ClaimEta): string {
  if (eta.total === 0) return "";
  if (eta.done >= eta.total) return "已完成";
  if (eta.building) {
    return `已建出 ${eta.created} / ${eta.total} 个空草稿，建成后开始逐件写入`;
  }
  if (eta.remainingSeconds !== null) {
    const speed = eta.secondsPerItem !== null
      ? `每件约 ${eta.secondsPerItem.toFixed(1)} 秒` : "";
    const left = `还剩约 ${formatDuration(eta.remainingSeconds)}`;
    return speed ? `${left} · ${speed}` : left;
  }
  if (eta.done === 0) {
    // 一件都没完成：说清在等什么，比「0%」有用
    return "正在建空草稿并写入第一件，通常每件几秒";
  }
  return `已完成 ${eta.done} 件，再几件就能估算出剩余时间`;
}

/**
 * 采集/准备阶段那句补充说明（2026-12-01）。
 *
 * 背景：当天两个批次卡在 `stage=copying`、`created=0` 十几分钟，界面上
 * 只有一句「正在批量复制采集箱载体」，负责人无法判断是慢还是死了
 * （「好像就蒋新余的在弄，其他的要等这个弄完吗」）。
 *
 * 现在把后端上报的「已建出多少 / 第几次 / 已用多久」摊开说清楚：
 *   · 还在正常尝试 → 「正在准备第 3 个货源（已用 2 分 10 秒）」
 *   · 等妙手采集 → 「正在等妙手采集第 4/12 次」
 *
 * 返回空串表示这个阶段没什么可补的，调用方不要渲染。
 */
export function claimStageHint(progress: ClaimProgressLike | undefined): string {
  if (!progress) return "";
  const elapsed = asNumber(progress.elapsed);
  const attempt = asNumber(progress.attempt);
  const rounds = asNumber(progress.rounds);
  const built = asNumber(progress.built);
  const need = asNumber(progress.need);

  const parts: string[] = [];
  const stage = progress.stage;

  if (stage === "waiting" && rounds !== undefined && attempt !== undefined) {
    parts.push(`正在等妙手采集（第 ${attempt} / ${rounds} 次）`);
  } else if (stage === "collect" || stage === "copying") {
    if (attempt !== undefined && attempt > 1) {
      parts.push(`第 ${attempt} 次尝试准备货源`);
    }
    if (need !== undefined && built !== undefined) {
      parts.push(`已建出 ${built} / 还缺 ${need} 件`);
    }
  } else if (stage === "collect_failed" || stage === "link_failed") {
    parts.push("这条货源准备失败，正在换下一条");
  } else if (stage === "reuse") {
    parts.push("复用已有草稿作为载体");
  } else if (stage === "fill_retry") {
    // 单件瞬时失败原地重试（2026-12-26）：说清是「重试」不是「卡住」
    parts.push(attempt !== undefined && rounds !== undefined
      ? `妙手抖动，正在重试这一件（第 ${attempt} / ${rounds} 次）`
      : "妙手抖动，正在重试这一件");
  }

  // 已用时间放在最后：超过 90 秒才说，短了没意义（正常一件只要几秒）。
  if (elapsed !== undefined && elapsed >= 90) {
    parts.push(`已用 ${formatDuration(elapsed)}`);
  }
  return parts.join(" · ");
}
