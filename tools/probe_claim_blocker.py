"""重新定位：两个批次卡在 created=0 到底卡在哪一步。

## 前一次判断错在哪（2026-12-01）

我先前说「该账号公共箱里没有 status=success 的可复用商品，只能走链接池
现采」。实测 data（tools/probe_common_box_scope.py）打翻了这个说法：

    acc=8 奚佳玥  20 行 / success 20
    acc=3 蒋新宇  20 行 / success 19
    acc=4 赖彩红  20 行 / success 20

三个客户的公共箱都有一堆可复用载体。而且 `collect_carriers` 只取**第一条**
success，跟「够不够用」本来无关。

所以真正的卡点必须从别处找。这个脚本按「公共箱第一条 success 的
commonId」逐账号验证：能不能真的复制出草稿。
"""
from __future__ import annotations

import sys

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal            # noqa: E402
from models.account import Account             # noqa: E402
from services import account_service           # noqa: E402

TARGET_NAMES = ("蒋新宇", "赖彩红", "奚佳玥")


def main() -> None:
    db = SessionLocal()
    try:
        accounts = db.query(Account).all()
        picked = [a for a in accounts
                  if any(t in str(a.name or "") for t in TARGET_NAMES)]
        for acc in picked:
            label = f"acc={acc.id} {str(acc.name or '')[:8]}"
            client = None
            try:
                _, client = account_service.client_for(db, acc.id)
                # 1. 第一条 success 的公共箱载体
                listing = client.common_box_list(page_no=1, page_size=20)
                rows = (listing.get("data") or {}).get("detailList") or []
                first_ok = None
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    st = str(row.get("status") or "").lower()
                    cid = row.get("commonCollectBoxDetailId")
                    if st in {"success", "collectsuccess"} and str(cid).isdigit():
                        first_ok = int(cid)
                        break
                print(f"{label:18} 公共箱首条 success = {first_ok}")

                # 2. 采集箱现状（复制前的快照规模）
                try:
                    snap = client.search_collect_box(page_no=1, page_size=1)
                    total = (snap.get("data") or {}).get("total")
                    print(f"{'':18} 采集箱总量 = {total}")
                except Exception as exc:  # noqa: BLE001
                    print(f"{'':18} 采集箱查询失败：{str(exc)[:80]}")

                # 3. 只读：确认这条公共箱载体读详情是否有 ossMd5 / 是否可复制
                if first_ok:
                    try:
                        detail = client.common_box_detail(first_ok)
                        info = ((detail.get("data") or {})
                                .get("editCommonCollectBoxDetail")
                                or (detail.get("data") or {}))
                        attrs = info.get("sourceAttrs") or []
                        long_attrs = [a for a in attrs
                                      if isinstance(a, dict)
                                      and len(str(a.get("value") or "")) > 255]
                        print(f"{'':18} 详情可读: title={str(info.get('title'))[:24]!r} "
                              f"sourceAttrs={len(attrs)} 超255={len(long_attrs)}")
                    except Exception as exc:  # noqa: BLE001
                        print(f"{'':18} 详情读取失败：{str(exc)[:100]}")
            except Exception as exc:  # noqa: BLE001
                print(f"{label:18} 失败：{str(exc)[:110]}")
            finally:
                if client is not None:
                    client.close()
    finally:
        db.close()


if __name__ == "__main__":
    main()
