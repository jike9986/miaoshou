// 认领进度换算的用例（2026-11-30）。
//
// 关键不变量：
//   1. 复制阶段（processed=0 但 created 在涨）不能显示 0%；
//   2. 样本不足时不给预计时间（假估算比没有更糟）；
//   3. 撞抖动时不要拿异常速度把预估拉到几小时；
//   4. 完成态不能倒退到 99%；
//   5. 速度必须扣掉首件预热 —— 否则前 10 件会算出 12~15 秒/件，
//      而真实稳态是 3.6~5.8 秒（2026-11-30 负责人截图那次）。

import assert from "node:assert/strict";
import test from "node:test";
import { claimEta, claimEtaText, claimStageHint, formatDuration } from "./claimEta.ts";

const T0 = 1_800_000_000_000; // 固定基准，毫秒
const T0S = T0 / 1000;

/** 组内进度：processed 件、组起点 T0S、现在 T0+elapsedMs */
function groupProgress(processed, elapsedMs, extra) {
  return {
    offset: 0,
    total: 267,
    groupSize: 100,
    processed,
    created: 100,
    groupStartedAt: T0S,
    ...(extra || {}),
  };
}

test("复制阶段：processed=0 但 created 在涨，不能显示 0%", () => {
  const eta = claimEta({
    progress: { offset: 0, total: 267, groupSize: 100,
      processed: 0, created: 37, groupStartedAt: T0S },
    total: 267,
    currentIndex: 0,
    active: true,
    now: T0 + 300_000, // 5 分钟
  });
  assert.equal(eta.building, true);
  assert.equal(eta.created, 37);
  const text = claimEtaText(eta);
  assert.match(text, /已建出 37 \/ 267/);
  assert.doesNotMatch(text, /^0%/);
});

test("★ 首件预热已扣除：268 件那批前 10 件不该算出 12 秒/件", () => {
  // 实测：第 1 件 14 秒，之后每件 4 秒。
  // 10 件做完时真实已用 14 + 9×4 = 50 秒。
  // 不扣预热的话 50/10 = 5.0 秒/件（还行），但 12 件时会算出
  // (14 + 11×4)/12 = 4.83 —— 关键是要贴近 4 而不是被首件拖到 12。
  const eta = claimEta({
    progress: groupProgress(10, 50_000),
    total: 268,
    currentIndex: 0,
    active: true,
    now: T0 + 50_000,
  });
  // (50 - 8) / 9 = 4.67 秒/件
  assert.ok(eta.secondsPerItem !== null, "应该能算出速度");
  assert.ok(eta.secondsPerItem > 4 && eta.secondsPerItem < 5.5,
    `速度应该接近真实 4 秒，实际 ${eta.secondsPerItem?.toFixed(2)}`);
});

test("★ 首件那 14 秒不会被摊进每一件", () => {
  // 极端一点的样本：3 件做完用了 20 秒（14 + 3 + 3）
  const eta = claimEta({
    progress: groupProgress(3, 20_000),
    total: 268, currentIndex: 0, active: true, now: T0 + 20_000,
  });
  // (20 - 8) / 2 = 6.0 秒/件；不扣预热会是 20/3 = 6.7，越往后越接近 3
  assert.ok(eta.secondsPerItem !== null);
  assert.ok(eta.secondsPerItem <= 7,
    `不该把首件 14 秒全摊进来，实际 ${eta.secondsPerItem?.toFixed(2)}`);
});

test("★ 组内口径：第二组 offset=100 不拿跨组累计去除以组内时间", () => {
  // 第二组从 offset=100 开始，本组刚做完 20 件、用了 80 秒 → 4 秒/件。
  // 如果错用 (offset+processed)/(组内时间) = 120/80 = 1.5 秒/件就离谱了。
  const eta = claimEta({
    progress: { offset: 100, total: 267, groupSize: 100, processed: 20,
      created: 100, groupStartedAt: T0S },
    total: 267, currentIndex: 100, active: true, now: T0 + 80_000,
  });
  assert.equal(eta.done, 120, "展示口径仍是跨组累计");
  // (80 - 8) / 19 = 3.79 秒/件
  assert.ok(eta.secondsPerItem !== null);
  assert.ok(eta.secondsPerItem > 3 && eta.secondsPerItem < 4.5,
    `速度应该约 4 秒，实际 ${eta.secondsPerItem?.toFixed(2)}`);
});

test("件级进度：给出速度与预计剩余", () => {
  // 第 1 件 14 秒 + 之后每件 4 秒；30 件做完 = 14 + 29×4 = 130 秒
  const eta = claimEta({
    progress: groupProgress(30, 130_000),
    total: 268, currentIndex: 0, active: true, now: T0 + 130_000,
  });
  assert.equal(eta.done, 30);
  assert.equal(eta.building, false);
  // (130 - 8) / 29 = 4.21 秒/件；剩 238 件 → 约 1001 秒
  assert.ok(eta.secondsPerItem > 4 && eta.secondsPerItem < 4.5);
  assert.ok(eta.remainingSeconds > 900 && eta.remainingSeconds < 1100,
    `剩余应约 1000 秒，实际 ${eta.remainingSeconds}`);
  assert.equal(eta.percent, 11);
  assert.match(claimEtaText(eta), /还剩约/);
});

test("样本不足 3 件时不给预计时间", () => {
  const eta = claimEta({
    progress: groupProgress(2, 20_000),
    total: 100, currentIndex: 0, active: true, now: T0 + 20_000,
  });
  assert.equal(eta.secondsPerItem, null);
  assert.equal(eta.remainingSeconds, null);
  assert.match(claimEtaText(eta), /再几件就能估算/);
});

test("撞抖动（20 分钟 1 件）不拿异常速度推算", () => {
  const eta = claimEta({
    progress: groupProgress(1, 1_200_000),
    total: 267, currentIndex: 0, active: true, now: T0 + 1_200_000,
  });
  assert.equal(eta.secondsPerItem, null);
  assert.equal(eta.remainingSeconds, null);
});

test("一组里件数少也不会算出负数速度", () => {
  // 只做 1 件但已过 5 秒：steadyItems = 0，不能除零
  const eta = claimEta({
    progress: groupProgress(1, 5_000),
    total: 267, currentIndex: 0, active: true, now: T0 + 5_000,
  });
  assert.equal(eta.secondsPerItem, null);
});

test("跨组累计：offset + processed 才是整批已处理", () => {
  const eta = claimEta({
    progress: { offset: 200, total: 480, groupSize: 80, processed: 10,
      created: 80, groupStartedAt: T0S },
    total: 480, currentIndex: 200, active: true, now: T0 + 50_000,
  });
  assert.equal(eta.done, 210);
  assert.equal(eta.percent, 44);
});

test("完成态：满 100% 且不倒退", () => {
  const eta = claimEta({
    progress: { offset: 200, total: 267, groupSize: 67, processed: 67 },
    total: 267, currentIndex: 267, active: false,
  });
  assert.equal(eta.done, 267);
  assert.equal(eta.percent, 100);
  assert.equal(eta.remainingSeconds, 0);
  assert.equal(claimEtaText(eta), "已完成");
});

test("在跑时不显示 100%（还没落定的话不能让用户以为完了）", () => {
  const eta = claimEta({
    progress: groupProgress(10, 45_000),
    total: 10, currentIndex: 0, active: true, now: T0 + 45_000,
  });
  assert.ok(eta.percent <= 99, `在跑时不该到 100，实际 ${eta.percent}`);
});

test("没选过店铺/空任务不崩", () => {
  const eta = claimEta({ progress: undefined, total: 0, currentIndex: 0, active: true });
  assert.equal(eta.total, 0);
  assert.equal(eta.percent, 0);
  assert.equal(claimEtaText(eta), "");
});

test("formatDuration 说人话", () => {
  assert.equal(formatDuration(45), "45 秒");
  assert.equal(formatDuration(60), "1 分");
  assert.equal(formatDuration(150), "2 分 30 秒");
  assert.equal(formatDuration(3900), "1 小时 5 分");
  assert.equal(formatDuration(null), "");
  assert.equal(formatDuration(Number.NaN), "");
});

// --- 采集阶段存活信号（2026-12-01）------------------------------------------
// 现场：两个批次卡在 stage=copying、created=0 十几分钟，界面上只有一句
// 「正在批量复制采集箱载体」，负责人问「其他的要等这个弄完吗」。

test("★ 等妙手采集时报「第几次 / 共几次」", () => {
  const hint = claimStageHint({
    stage: "waiting", attempt: 4, rounds: 12, commonId: 123,
  });
  assert.match(hint, /第 4 \/ 12 次/);
});

test("★ 采集尝试超过一次时说出来（不是静默重试）", () => {
  const hint = claimStageHint({
    stage: "collect", attempt: 3, built: 0, need: 100, elapsed: 250,
  });
  assert.match(hint, /第 3 次尝试/);
  assert.match(hint, /已建出 0 \/ 还缺 100 件/);
  assert.match(hint, /已用 4 分 10 秒/);
});

test("第一次尝试不啰嗦（正常路径不该被这些字填满）", () => {
  const hint = claimStageHint({
    stage: "collect", attempt: 1, built: 0, need: 100, elapsed: 5,
  });
  assert.doesNotMatch(hint, /第 1 次尝试/);
  assert.doesNotMatch(hint, /已用/, "5 秒不该提已用时间");
});

test("已用不到 90 秒不显示（避免正常件也被噪音占位）", () => {
  const hint = claimStageHint({ stage: "collect", elapsed: 80 });
  assert.doesNotMatch(hint, /已用/);
});

test("货源失败要说「正在换下一条」", () => {
  const hint = claimStageHint({ stage: "link_failed", elapsed: 130 });
  assert.match(hint, /换下一条/);
});

test("没有采集字段时返回空串（调用方不渲染）", () => {
  assert.equal(claimStageHint(undefined), "");
  assert.equal(claimStageHint({ stage: "saving", processed: 10 }), "");
});
