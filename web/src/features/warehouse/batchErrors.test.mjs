// 批次错误显示口径的用例（2026-12-08）。
//
// 负责人：「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」。
//
// 关键不变量：
//   1. 账号级永久错误（没授权「阿里1688」采集源）必须能变成一条可直接上屏的
//      文案 + 动作，不能因为后端字段升级就丢；
//   2. 老批次存的是纯字符串 / 老结构，历史任务不能白屏；
//   3. 同一句原因反复出现只显示一条（500 件失败 = 1 条文案，不是 500 条）；
//   4. 授权类的语气要和「商品数据坏了」区分开 —— 前者重试无用、去后台就能修。

import assert from "node:assert/strict";
import test from "node:test";
import {
  batchErrorAdvice,
  batchErrorTone,
  displayableBatchErrors,
  normalizeBatchError,
} from "./batchErrors.ts";

// 后端实际会写进 Batch.errors 的形状（见 claim_job_service._permanent_error_record）
const UNAUTHORIZED_1688 = {
  kind: "permanent",
  code: "fail",
  message: "该妙手账号还没有授权「阿里1688」采集源，所以货源链接一律采集失败。",
  action: "用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定「阿里1688」采集源；授权后重新认领即可。",
  channel: "阿里1688",
  needAuth: true,
  upstream: "妙手接口失败 [fail]：未授权【阿里1688】，请先授权",
  at: 1_800_000_000_000,
};

test("永久错误原样上屏：文案 + 动作都在", () => {
  const item = normalizeBatchError(UNAUTHORIZED_1688, 0);
  assert.ok(item);
  assert.equal(item.kind, "permanent");
  assert.equal(item.needAuth, true);
  assert.equal(item.channel, "阿里1688");
  assert.match(item.message, /阿里1688/);
  assert.match(item.action, /妙手后台/);
});

test("授权类语气要说明重试无用", () => {
  const item = normalizeBatchError(UNAUTHORIZED_1688, 0);
  assert.ok(item);
  assert.equal(batchErrorTone(item), "auth");
  assert.match(batchErrorAdvice(item), /重试不会自己好/);
  assert.match(batchErrorAdvice(item), /重新认领/);
});

test("老批次纯字符串也能显示", () => {
  const item = normalizeBatchError("任务中断，未处理商品仍为待处理", 0);
  assert.ok(item);
  assert.equal(item.message, "任务中断，未处理商品仍为待处理");
  assert.equal(item.needAuth, false);
});

test("老结构（detailId + message）不丢文案", () => {
  const item = normalizeBatchError(
    { detailId: "586", message: "下游服务响应超时", attempt: 2, at: 1 },
    0,
  );
  assert.ok(item);
  assert.equal(item.message, "下游服务响应超时");
  assert.equal(item.kind, "failure");
});

test("空条目直接跳过，不渲染空行", () => {
  assert.equal(normalizeBatchError(null), null);
  assert.equal(normalizeBatchError(""), null);
  assert.equal(normalizeBatchError({ message: "   " }), null);
  assert.equal(normalizeBatchError(undefined), null);
});

test("同一原因只显示一条（500 件全失败 = 1 条）", () => {
  const rows = Array.from({ length: 500 }, () => ({
    detailId: "586", message: "未授权【阿里1688】，请先授权", at: 1,
  }));
  const shown = displayableBatchErrors(rows);
  assert.equal(shown.length, 1);
  assert.match(shown[0].message, /阿里1688/);
});

test("不同原因都要保留", () => {
  const shown = displayableBatchErrors([
    UNAUTHORIZED_1688,
    { kind: "failure", message: "商品字段超长", at: 2 },
    { kind: "interrupted", message: "任务中断", at: 3 },
  ]);
  assert.equal(shown.length, 3);
  assert.equal(shown[0].kind, "permanent");
});

test("逐件失败的语气与授权类不同", () => {
  const auth = normalizeBatchError(UNAUTHORIZED_1688, 0);
  const failure = normalizeBatchError(
    { kind: "failure", message: "商品字段超长", failedCount: 3, at: 2 }, 1,
  );
  const interrupted = normalizeBatchError(
    { kind: "interrupted", message: "任务中断", at: 3 }, 2,
  );
  assert.equal(batchErrorTone(auth), "auth");
  assert.equal(batchErrorTone(failure), "danger");
  assert.equal(batchErrorTone(interrupted), "warning");
  assert.match(batchErrorAdvice(failure), /展开明细/);
});

test("未知结果提醒先去采集箱核对", () => {
  const item = normalizeBatchError(
    { message: "复制结果未确认", unknownResult: true, at: 1 }, 0,
  );
  assert.ok(item);
  assert.equal(item.kind, "unknown");
  assert.match(batchErrorAdvice(item), /采集箱/);
});

test("空列表返回空数组（卡片不显示错误区）", () => {
  assert.deepEqual(displayableBatchErrors(null), []);
  assert.deepEqual(displayableBatchErrors([]), []);
});
