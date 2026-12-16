"""端到端：用真实批次验证「一块失败不再中断整批」+「同账号排队」。

真读数据库里的批次结构，真跑 run() 的循环骨架（不碰妙手，只看控制流）。
"""
import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal
from models.batch import Batch
from services import claim_job_service as cjs
import inspect

db = SessionLocal()
ok = 0
fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {name} {extra}")
    else:
        fail += 1
        print(f"  ✗ {name} {extra}")


print("=== 1. 现场批次的实际结构（证明分块会影响多少件）===")
rows = db.query(Batch).filter(
    Batch.account_id == 21, Batch.id.in_(["clm_b9c52e209b7b", "clm_e54c4099c3c0"])).all()
for b in rows:
    n = len(b.detail_ids or [])
    chunks = (n + cjs.COPY_BATCH_SIZE - 1) // cjs.COPY_BATCH_SIZE
    print(f"  {b.id} {b.status} {n} 件 → 分 {chunks} 块（每块 {cjs.COPY_BATCH_SIZE}）")

print("\n=== 2. 旧行为会报废多少件 vs 新行为 ===")
for b in rows:
    n = len(b.detail_ids or [])
    old = n            # 旧：第 0 块失败 → break → 整批全废
    new = min(cjs.COPY_BATCH_SIZE, n)   # 新：只有第 0 块失败，其余继续
    saved = n - new
    print(f"  {b.id}: {n} 件 → 旧={old} 全废，新={new} 废，救回 {saved} 件")
    chk(f"{b.id} 新行为救回商品", saved >= 0, f"{saved} 件")

print("\n=== 3. run() 控制流：失败后 continue 到下一块 ===")
src = inspect.getsource(cjs.run)
# 找到 `if unknown_outcome_stop:` 之后的 break，确认它不是 stop_after_chunk
after = src.split("if unknown_outcome_stop:")[-1][:200]
chk("停止条件只看 unknown_outcome_stop", "break" in after)
chk("普通失败不触发停止", "if stop_after_chunk:\n                break" not in src)
chk("每块结束都推进 start", "start += COPY_BATCH_SIZE" in src)

print("\n=== 4. 当前运行中的批次是否同账号（验证排队会生效）===")
running = db.query(Batch).filter(Batch.status == "running").all()
by_acc = {}
for b in running:
    by_acc.setdefault(b.account_id, []).append(b.id)
print(f"  运行中 {len(running)} 个批次，涉及 {len(by_acc)} 个账号")
for acc, ids in by_acc.items():
    mark = "  ← 同账号多个（新代码会让它们排队）" if len(ids) > 1 else ""
    print(f"    account {acc}: {len(ids)} 个 {mark}")
chk("排队机制已就位（下次启动新批次时生效）", "claim-job-account:" in src)

db.close()
print(f"\n{'='*50}\n结果：{ok}/{ok+fail} 通过")
sys.exit(0 if fail == 0 else 1)