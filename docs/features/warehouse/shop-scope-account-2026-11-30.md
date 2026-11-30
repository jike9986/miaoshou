# 店铺选择必须与妙手账号绑定（2026-11-30）

## 事故现象

负责人：「点过别人的店，切账号后 shopId 不变，静默认领到别人店里。」

复现路径：

1. 连接账号 A，在顶部下拉选中店铺 `shop-9`（属于 A）；
2. 切到账号 B —— 下拉的店铺列表换成了 B 的店铺，但 `currentShopId`
   仍然是 `shop-9`；
3. 点「认领」：请求体带的是 `shopId=shop-9, accountId=B`，
   商品被写进账号 A 的店铺。

最坏情况是「两个账号有同号店铺」或「B 根本没有这家店」——后者妙手会
报错，前者**完全无声**。

## 根因

`web/src/features/stores.ts` 的店铺存档只写 `shopId`：

```ts
window.localStorage.setItem(key, shopId);   // 缺 accountId
```

`shopId` 只在妙手账号内唯一。存档里没有账号信息，读取时就无法判断
「这个店铺是不是当前账号的」。同时 `AccountSwitcher` 的账号切换回调
只重置了店铺 id，没有把「归属账号」一起改掉。

## 修法

### 1. 存档格式改成 `accountId:shopId`

```ts
window.localStorage.setItem(key, `${accountId}:${shopId}`);
```

读取时校验账号：

- 存档里的 accountId ≠ 当前 accountId → 返回 `null`（当作未选）；
- 老存档（裸 `shopId`，没有冒号）→ **一律丢弃**并清掉。无法判断归属的
  存档留在那里，下次换账号就会重演同一个 bug。
- 没有 accountId 上下文时不返回任何店铺。

### 2. store 里加 `currentShopAccountId`

`currentShopId` 和 `currentShopAccountId` 成对存在，缺一不可。
新增三个动作：

| 动作 | 用途 |
|---|---|
| `setCurrentShop(shopId, accountId)` | 正确写法，两个值必须同时给 |
| `setCurrentShopId(shopId)` | 兼容旧调用点；不带账号时**不落盘** |
| `syncCurrentShopFromStorage(accountId)` | 账号一确定就按账号恢复存档 |

### 3. 业务页统一用 `useScopedShopId(accountId)`

```ts
export function useScopedShopId(accountId: string | null | undefined): string | null {
  const shopId = useSessionStore((state) => state.currentShopId);
  const shopAccountId = useSessionStore((state) => state.currentShopAccountId);
  if (!shopId || !accountId || shopAccountId !== accountId) return null;
  return shopId;
}
```

改造点：`WarehousePage`（认领、发布、批量操作）、`AutomationPage`
（自动分配店铺）。账号对不上时返回 `null`，这些入口走既有的
「请先选择要认领到的店铺」分支 —— **物理上不可能**把认领写进别人的店。

### 4. 账号切换回调带上新账号

`UnlockPage` 的 `selectAccount.onSuccess` 里，`setCurrentShop` 现在传
`result.accountId`。原来只传 shopId，等于在存档里留一个没有归属的
选择，下次切账号就中招。

## 测试

`web/src/features/stores.scoped-shop.test.mjs`（7 个用例，跑真实 zustand
store，不走 React —— 串账号是存储层的 bug，在渲染层测不到存档内容）：

- 存档写入 `accountId:shopId`，不是裸 shopId；
- 切到别账号：存档里别人的店铺不会被认成本账号的选择，且切回去能恢复；
- 两个账号都有 `shopId=1001` 时不串；
- 老格式存档一律丢弃并清掉；
- 只给 shopId 不给账号不会落盘；
- 清空选择时连归属一起清掉。

```bash
cd web && node --test src/features/stores.scoped-shop.test.mjs
```

## 别踩回去

- **不要**为了让「切账号后店铺好像还记得」而放宽 `useScopedShopId` 的
  账号校验。记住一个不属于当前账号的店铺没有任何正确用途。
- **不要**把老存档「迁移」成 `当前账号:旧shopId`。不知道归属的店铺
  猜不得，重选一次的成本远小于认领进错店。
