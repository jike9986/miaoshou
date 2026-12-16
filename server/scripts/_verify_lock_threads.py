"""真跑：同账号锁在**同一进程内**是否互斥（服务的真实拓扑）。

服务的锁是 `core/locks.py` 的 `threading.Lock`（进程内），而 uvicorn 用
`--workers 1` 单进程启动 —— 所以进程内锁就等于全局锁。

上一个验证脚本用两个 SessionLocal 在同一线程里测，测不出互斥（同一线程
可重入同一个 key 会被 _HELD_ATTR 挡掉）。这里用**两个线程**，才是真实场景：
两个任务线程抢同一个 account。
"""
import sys, threading, time
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from core import errors
from core.locks import hold_for_session
from db.session import SessionLocal

KEY = "claim-job-account:VERIFY-THREAD"
results = {}


def worker(name, hold_seconds, start_evt, done_evt):
    db = SessionLocal()
    try:
        start_evt.wait()
        try:
            hold_for_session(db, [KEY], blocking=False)
            results[name] = "got"
            print(f"  [{name}] 拿到锁")
            time.sleep(hold_seconds)
            db.commit()          # 事务结束 → 自动放锁
            print(f"  [{name}] 已释放")
        except errors.AppError as exc:
            code = str(getattr(exc, "code", "") or "")
            results[name] = "busy" if code == errors.CONFLICT_BUSY else code
            print(f"  [{name}] 被拒 code={code}")
        finally:
            try:
                db.rollback()
            except Exception:
                pass
            done_evt.set()
    finally:
        db.close()


print("=== 线程 A 先拿锁，线程 B 同时抢 ===")
a_start, a_done = threading.Event(), threading.Event()
b_start, b_done = threading.Event(), threading.Event()

ta = threading.Thread(target=worker, args=("A", 3, a_start, a_done))
ta.start()
a_start.set()
time.sleep(0.5)               # 确保 A 先拿到

tb = threading.Thread(target=worker, args=("B", 1, b_start, b_done))
tb.start()
b_start.set()

a_done.wait(timeout=10)
b_done.wait(timeout=10)
ta.join()
tb.join()

print(f"\n  A = {results.get('A')}   B = {results.get('B')}")
ok = results.get("A") == "got" and results.get("B") == "busy"
print(f"  {'✓ 互斥生效：同账号第二个任务被排队挡住' if ok else '✗ 互斥失效'}")

print("\n=== 再验证：A 释放后 B 能拿到 ===")
c_start, c_done = threading.Event(), threading.Event()
tc = threading.Thread(target=worker, args=("C", 0.1, c_start, c_done))
tc.start()
c_start.set()
c_done.wait(timeout=10)
tc.join()
print(f"  C = {results.get('C')}")
ok2 = results.get("C") == "got"
print(f"  {'✓ 锁释放后可获取' if ok2 else '✗ 锁没释放'}")

sys.exit(0 if (ok and ok2) else 1)