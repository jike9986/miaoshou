// 认领任务的进度换算：百分比、速度、预计剩余。
//
// ## 为什么单独一个文件（2026-11-30）
//
// 负责人：「这个认领的时候最好有对应的预计时间啊什么的，因为一直是 0
// 其实很慢，已经五分钟了还是显示这个」。
//
// 原来的进度只有「本组已处理件数」一个口径，而认领分两个阶段：
//
//   ① 复制：用公共箱的空草稿复制出 N 份。这阶段 `processed` 恒为 0，
//      只有 `created` 在涨。UI 只读 processed → 复制期间全程 0%。
//   ② 写入：逐件覆盖内容，每件约 6~10 秒（实测 267 件那批 10.1 秒/件）。
//
// 五个批次实测（create→update 的总时长）：
//
//   7 件    7.0 分  60.1 秒/件   ← 首件含建仓/类目预热，明显偏慢
//   16 件   1.3 分   5.0 秒/件
//   20 件   1.5 分   4.6 秒/件
//   50 件  14.7 分  17.7 秒/件   ← 中途撞上游抖动
//   267 件 16.8 分  10.1 秒/件   ← 首组 100 件
//   480 件 52.5 分   6.6 秒/件
//
// 所以「预计剩余」不能拍一个常数。这里用**本批已完成的实测速度**推算，
// 并且只在样本足够（≥3 件）时给结论 —— 样本太少时任何估算都是假的。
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
  startedAt?: number;
  warehouseId?: string;
}

/** 至少完成这么多件才给速度/预计时间，少了没意义。 */
const MIN_SAMPLES_FOR_ESTIMATE = 3;
/** 低于这个速度就认为撞上抖动，不拿它推算剩余（会把预估拉到几小时）。 */
const MAX_SECONDS_PER_ITEM = 120;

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
  /** 本组已建出的空草稿数（复制阶段）+ 是否处于复制阶段 */
  created: number;
  building: boolean;
  /** 秒/件；样本不足或速度异常时为 null */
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

  const startedAt = asNumber(progress?.startedAt);
  let secondsPerItem: number | null = null;
  if (done >= MIN_SAMPLES_FOR_ESTIMATE && startedAt) {
    const elapsed = at / 1000 - startedAt;
    if (elapsed > 0) {
      const per = elapsed / done;
      // 撞抖动时（20 分钟只做完 1 件）不要拿这个速度吓人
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
    const speed = eta.secondsPerItem !== null ? `${eta.secondsPerItem.toFixed(1)} 秒/件` : "";
    const left = `还剩约 ${formatDuration(eta.remainingSeconds)}`;
    return speed ? `${left} · 当前 ${speed}` : left;
  }
  if (eta.done === 0) {
    // 一件都没完成：说清在等什么，比「0%」有用
    return "正在建空草稿并写入第一件，通常每件 5~15 秒";
  }
  return `已完成 ${eta.done} 件，再几件就能估算出剩余时间`;
}
