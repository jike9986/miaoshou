/**
 * 批次错误的**显示口径**（2026-12-08）。
 *
 * ## 为什么单独抽一个文件
 *
 * 负责人：「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」。
 *
 * 原来 `Batch.errors` 只有「纯字符串 / 逐件失败行」两种老形状，而且卡片上
 * 只在 `status === "failed"` 时显示第一条 `results` 里失败件的 message。
 * 账号级问题（妙手账号没授权「阿里1688」采集源 → 每条货源链接都采集失败）
 * 藏得很深：要点「查看明细」逐件翻才看得到一句话。
 *
 * 现在后端写结构化记录：
 *
 *     {kind: "permanent", needAuth: true, channel: "阿里1688",
 *      message: "该妙手账号还没有授权「阿里1688」采集源…",
 *      action: "用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定…"}
 *
 * 老批次里存的是字符串或 `{detailId, message}`，两种都要能显示 —— 历史任务
 * 不能因为字段升级白屏。
 */

export interface BatchErrorLike {
  kind?: string;
  code?: string;
  message?: string;
  action?: string;
  needAuth?: boolean;
  channel?: string;
  failedCount?: number;
  at?: number;
  detailId?: string;
  attempt?: number;
  unknownResult?: boolean;
}

export interface DisplayableBatchError {
  /** 稳定 key：同一条错误重复出现时要能分辨 */
  key: string;
  /** 主文案（必须是能直接看的一句话） */
  message: string;
  /** 该做什么；空串表示没有什么可操作的 */
  action: string;
  /** permanent / failure / interrupted / unknown */
  kind: string;
  needAuth: boolean;
  channel: string;
  failedCount: number;
}

function textOf(value: unknown): string {
  if (typeof value === "string") return value.trim();
  return "";
}

/**
 * 把一条 `Batch.errors` 规范成显示单元。纯字符串（老后端）也接。
 *
 * 返回 `null` 表示这条没内容，渲染时直接跳过（空行会让卡片看起来像坏了）。
 */
export function normalizeBatchError(
  raw: BatchErrorLike | string | null | undefined,
  index = 0,
): DisplayableBatchError | null {
  if (typeof raw === "string") {
    const message = textOf(raw);
    if (!message) return null;
    return {
      key: `legacy-${index}-${message.slice(0, 24)}`,
      message,
      action: "",
      kind: "failure",
      needAuth: false,
      channel: "",
      failedCount: 0,
    };
  }
  if (!raw || typeof raw !== "object") return null;
  const message = textOf(raw.message);
  if (!message) return null;
  const kind = textOf(raw.kind) || (raw.unknownResult ? "unknown" : "failure");
  return {
    key: `${kind}-${textOf(raw.detailId)}-${index}`,
    message,
    action: textOf(raw.action),
    kind,
    needAuth: raw.needAuth === true,
    channel: textOf(raw.channel),
    failedCount: Number(raw.failedCount) > 0 ? Number(raw.failedCount) : 0,
  };
}

/** 整批所有能显示的错误，去重（同一句反复出现只留一条）。 */
export function displayableBatchErrors(
  rows: Array<BatchErrorLike | string> | null | undefined,
): DisplayableBatchError[] {
  const seen = new Set<string>();
  const out: DisplayableBatchError[] = [];
  (rows ?? []).forEach((raw, index) => {
    const item = normalizeBatchError(raw, index);
    if (!item) return;
    const dedupeKey = `${item.kind}|${item.message}|${item.action}`;
    if (seen.has(dedupeKey)) return;
    seen.add(dedupeKey);
    out.push(item);
  });
  return out;
}

/**
 * 一条错误该用什么语气显示。
 *
 * `needAuth` 是**可以立刻解决**的：去后台授权就完事，不该和「商品数据坏了」
 * 用同一种红字吓人。所以授权类优先，且提示「授权后重新认领即可」。
 */
export function batchErrorTone(error: DisplayableBatchError): "auth" | "danger" | "warning" {
  if (error.needAuth) return "auth";
  if (error.kind === "interrupted" || error.kind === "unknown") return "warning";
  return "danger";
}

/** 给用户的一句话补充：授权类要说明「重试无用，别反复点」。 */
export function batchErrorAdvice(error: DisplayableBatchError): string {
  if (error.needAuth) {
    return "这是账号授权问题，重试不会自己好；授权完成后重新认领即可。";
  }
  if (error.kind === "interrupted" || error.kind === "unknown") {
    return "请先到妙手采集箱核对这些商品，再处理未成功的部分。";
  }
  if (error.failedCount > 0) {
    return "展开明细可以看到每一件的具体原因。";
  }
  return "";
}
