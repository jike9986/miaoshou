// 采购 / 统计 页面的模块级缓存（2026-12-26）
//
// 负责人：「采购点了要转半天；切到别的页面再回来还要等」。
// 后端有缓存，但页面一卸载 useState 就没了。这里把最近一次结果留在模块里
// （离开页面不丢）：命中就立刻渲染，接口回来再覆盖。

const store = new Map<string, { ts: number; value: unknown }>();

/** 60 秒（后端缓存也是 60 秒）：先秒开显示上次数据，1 分钟内自动更新到最新 */
export const PURCHASE_CACHE_TTL = 60 * 1000;

export function cacheGet<T>(key: string, ttlMs = PURCHASE_CACHE_TTL): T | null {
  const hit = store.get(key);
  if (!hit) return null;
  if (Date.now() - hit.ts > ttlMs) {
    store.delete(key);
    return null;
  }
  return hit.value as T;
}

export function cacheSet<T>(key: string, value: T): void {
  store.set(key, { ts: Date.now(), value });
}

export function cacheClear(prefix: string): void {
  for (const key of [...store.keys()]) {
    if (key.startsWith(prefix)) store.delete(key);
  }
}
