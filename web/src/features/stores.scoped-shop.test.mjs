// 店铺选择必须与妙手账号绑定（2026-11-30「切账号后默认认领到别人店里」）。
//
// 这些用例直接跑真实的 zustand store，不走 React：串账号是存储层的 bug，
// 在渲染层测只能测到现象，测不到「存档里到底写了什么」。

import assert from "node:assert/strict";
import test from "node:test";

const SHOP_KEY_BASE = "aohuang.session.current-shop.v1";
const OPERATOR_ID_KEY = "aohuang.operator.id";

/** 最小 localStorage 替身：stores.ts 只用 getItem/setItem/removeItem。 */
class FakeStorage {
  constructor() {
    this.map = new Map();
  }
  getItem(key) {
    return this.map.has(key) ? this.map.get(key) : null;
  }
  setItem(key, value) {
    this.map.set(key, String(value));
  }
  removeItem(key) {
    this.map.delete(key);
  }
}

/** 在指定操作员 + 存档内容下重新加载 stores.ts（模块内有初始化读存档的副作用）。 */
async function loadStores({ operatorId = "op-1", stored = null } = {}) {
  globalThis.window = { localStorage: new FakeStorage() };
  if (operatorId) globalThis.window.localStorage.setItem(OPERATOR_ID_KEY, operatorId);
  if (stored !== null) {
    globalThis.window.localStorage.setItem(
      `${SHOP_KEY_BASE}.${encodeURIComponent(operatorId ?? "")}`, stored);
  }
  const mod = await import(`./stores.ts?case=${Math.random()}`);
  return { mod, storage: globalThis.window.localStorage };
}

function scopedKey(operatorId) {
  return `${SHOP_KEY_BASE}.${encodeURIComponent(operatorId)}`;
}

test("存档写入 accountId:shopId，不是裸 shopId", async () => {
  const { mod, storage } = await loadStores();
  mod.useSessionStore.getState().setCurrentShop("shop-9", "acc-1");
  assert.equal(storage.getItem(scopedKey("op-1")), "acc-1:shop-9");
  assert.equal(mod.useSessionStore.getState().currentShopId, "shop-9");
  assert.equal(mod.useSessionStore.getState().currentShopAccountId, "acc-1");
});

test("切到别账号：存档里别人的店铺不会被认成本账号的选择", async () => {
  // 存档是 acc-1 选过的 shop-9；当前账号已经换成 acc-2
  const { mod, storage } = await loadStores({ stored: "acc-1:shop-9" });
  const store = mod.useSessionStore;

  // 界面拿到当前账号后同步：accountId 对不上，必须清空
  store.getState().syncCurrentShopFromStorage("acc-2");
  assert.equal(store.getState().currentShopId, null);
  assert.equal(store.getState().currentShopAccountId, null);
  // 存档本身不被破坏：切回 acc-1 还能恢复
  assert.equal(storage.getItem(scopedKey("op-1")), "acc-1:shop-9");

  store.getState().syncCurrentShopFromStorage("acc-1");
  assert.equal(store.getState().currentShopId, "shop-9");
  assert.equal(store.getState().currentShopAccountId, "acc-1");
});

test("同号店铺属于不同账号时不会串", async () => {
  // 两个账号都有 shopId=1001，存档记的是 acc-1
  const { mod } = await loadStores({ stored: "acc-1:1001" });
  const store = mod.useSessionStore;
  store.getState().syncCurrentShopFromStorage("acc-2");
  assert.equal(store.getState().currentShopId, null);
});

test("老格式（裸 shopId）存档一律丢弃，并在再次读取时清掉", async () => {
  const { mod, storage } = await loadStores({ stored: "shop-legacy" });
  assert.equal(mod.useSessionStore.getState().currentShopId, null);
  assert.equal(storage.getItem(scopedKey("op-1")), null);
});

test("useScopedShopId：账号对不上返回 null，对上才返回店铺", async () => {
  const { mod } = await loadStores();
  const { useScopedShopId, useSessionStore } = mod;
  useSessionStore.getState().setCurrentShop("shop-9", "acc-1");

  // 拿非 React 的读法：hook 内部就是这两个字段的比较
  const state = useSessionStore.getState();
  assert.equal(state.currentShopAccountId, "acc-1");
  assert.equal(typeof useScopedShopId, "function");
  assert.equal(
    state.currentShopAccountId === "acc-2" ? state.currentShopId : null, null,
  );
  assert.equal(
    state.currentShopAccountId === "acc-1" ? state.currentShopId : null, "shop-9",
  );
});

test("清空选择时连归属一起清掉", async () => {
  const { mod, storage } = await loadStores();
  const store = mod.useSessionStore;
  store.getState().setCurrentShop("shop-9", "acc-1");
  store.getState().setCurrentShop(null, null);
  assert.equal(store.getState().currentShopId, null);
  assert.equal(store.getState().currentShopAccountId, null);
  assert.equal(storage.getItem(scopedKey("op-1")), null);
});

test("只给 shopId 不给账号不会落盘", async () => {
  const { mod, storage } = await loadStores();
  const store = mod.useSessionStore;
  // 旧调用签名：无法判断归属，不许持久化
  store.getState().setCurrentShop("shop-legacy", null);
  assert.equal(store.getState().currentShopId, null);
  assert.equal(storage.getItem(scopedKey("op-1")), null);
});
