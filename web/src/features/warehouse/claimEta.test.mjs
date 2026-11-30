// 认领进度换算的用例（2026-11-30「一直是 0 其实很慢」）。
//
// 关键不变量：
//   1. 复制阶段（processed=0 但 created 在涨）不能显示 0%；
//   2. 样本不足时不给预计时间（假估算比没有更糟）；
//   3. 撞抖动时不要拿异常速度把预估拉到几小时；
//   4. 完成态不能倒退到 99%。

import assert from "node:assert/strict";
import test from "node:test";
import { claimEta, claimEtaText, formatDuration } from "./claimEta.ts";

const T0 = 1_800_000_000_000; // 固定基准，毫秒

test("复制阶段：processed=0 但 created 在涨，不能显示 0%", () => {
  const eta = claimEta({
    progress: { stage: "copying", offset: 0, total: 267, groupSize: 100,
      processed: 0, created: 37, startedAt: T0 / 1000 },
    total: 267,
    currentIndex: 0,
    active: true,
    now: T0 + 300_000, // 5 分钟
  });
  assert.equal(eta.building, true);
  assert.equal(eta.created, 37);
  // 文案要说清「已建出 37 / 267」，不是一句 0%
  const text = claimEtaText(eta);
  assert.match(text, /已建出 37 \/ 267/);
  assert.doesNotMatch(text, /^0%/);
});

test("件级进度：已处理多件后给速度与预计剩余", () => {
  const eta = claimEta({
    progress: { stage: "saving", offset: 0, total: 267, groupSize: 100,
      processed: 30, created: 100, startedAt: T0 / 1000 },
    total: 267,
    currentIndex: 0,
    active: true,
    now: T0 + 300_000, // 5 分钟做了 30 件 → 10 秒/件
  });
  assert.equal(eta.done, 30);
  assert.equal(eta.building, false);
  assert.equal(Math.round(eta.secondsPerItem), 10);
  // 剩 237 件 × 10 秒 ≈ 2370 秒
  assert.equal(eta.remainingSeconds, 2370);
  assert.equal(eta.percent, 11);
  assert.match(claimEtaText(eta), /还剩约 39 分 30 秒/);
});

test("样本不足 3 件时不给预计时间", () => {
  const eta = claimEta({
    progress: { offset: 0, total: 100, processed: 2, startedAt: T0 / 1000 },
    total: 100, currentIndex: 0, active: true, now: T0 + 20_000,
  });
  assert.equal(eta.secondsPerItem, null);
  assert.equal(eta.remainingSeconds, null);
  assert.match(claimEtaText(eta), /再几件就能估算/);
});

test("撞抖动（20 分钟 1 件）不拿异常速度推算", () => {
  const eta = claimEta({
    progress: { offset: 0, total: 267, processed: 1, startedAt: T0 / 1000 },
    total: 267, currentIndex: 0, active: true, now: T0 + 1_200_000,
  });
  // 1200 秒/件，超过 120 秒/件的阈值 → 拒绝估算
  assert.equal(eta.secondsPerItem, null);
  assert.equal(eta.remainingSeconds, null);
});

test("跨组累计：offset + processed 才是整批已处理", () => {
  const eta = claimEta({
    progress: { offset: 200, total: 480, groupSize: 80, processed: 10,
      startedAt: T0 / 1000 },
    total: 480, currentIndex: 200, active: true, now: T0 + 2_100_000,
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
    progress: { offset: 0, total: 10, processed: 10, startedAt: T0 / 1000 },
    total: 10, currentIndex: 0, active: true, now: T0 + 60_000,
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
