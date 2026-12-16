"""真跑验收：上游超时重试 + 同账号排队（在服务器真实 PostgreSQL 上）。

不用 mock，真调 hold_for_session、真判错误类型。
"""
import sys, time
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from core import errors
from core.locks import hold_for_session
from db.session import SessionLocal
from services import claim_job_service as cjs

ok = 0
fail = 0


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {name} {extra}")
    else:
        fail += 1
        print(f"  ✗ {name} {extra}")


print("=== 1. 上游瞬时错误必须重试 ===")
transient = [
    ("upstream_timeout", errors.upstream_timeout("妙手接口超时，请检查网络后重试")),
    ("rate_limit", errors.upstream_rate_limit("妙手接口限流，请稍后重试")),
    ("UPSTREAM_ERROR+响应超时",
     errors.AppError(errors.UPSTREAM_ERROR, "妙手接口失败：下游服务响应超时")),
    ("UPSTREAM_ERROR+502", errors.AppError(errors.UPSTREAM_ERROR, "502 Bad Gateway")),
]
for name, exc in transient:
    check(name, cjs._is_upstream_transient(exc), f"→ {cjs._is_upstream_transient(exc)}")

print("\n=== 2. 永久错误不许重试 ===")
permanent = [
    ("类目为空", errors.AppError(errors.UPSTREAM_ERROR, "商品必要字段诊断未通过：类目为空")),
    ("validation", errors.validation("cid 不能为空", field="cid")),
    ("FORBIDDEN", errors.AppError(errors.FORBIDDEN, "无权操作", status=403)),
]
for name, exc in permanent:
    check(name, not cjs._is_upstream_transient(exc),
          f"→ 可重试={cjs._is_upstream_transient(exc)}")

print("\n=== 3. BUSY 不混进上游重试 ===")
busy = errors.busy("这件正在发布中")
check("BUSY 走排队分支", cjs._is_busy_conflict(busy) and not cjs._is_upstream_transient(busy))

print("\n=== 4. 退避参数 ===")
b = cjs.UPSTREAM_RETRY_BACKOFF
check("3 次递增", len(b) == 3 and list(b) == sorted(b), f"→ {b}")
check("总退避 ≤30 秒", sum(b) <= 30, f"→ {sum(b)} 秒")

print("\n=== 5. 同账号排他锁真的互斥（真 PostgreSQL）===")
db1 = SessionLocal()
db2 = SessionLocal()
KEY = "claim-job-account:VERIFY"
try:
    print(f"  dialect = {db1.get_bind().dialect.name}")
    hold_for_session(db1, [KEY], blocking=False)
    db1.commit()
    print("    db1 已持锁")
    blocked = False
    try:
        hold_for_session(db2, [KEY], blocking=False)
    except errors.AppError as exc:
        blocked = str(getattr(exc, "code", "")) == errors.CONFLICT_BUSY
    check("db2 被拒（CONFLICT_BUSY）", blocked)

    db1.rollback()
    db1.commit()
    print("    db1 已释放")
    got = False
    try:
        hold_for_session(db2, [KEY], blocking=False)
        got = True
    except errors.AppError:
        got = False
    check("db2 释放后拿到锁", got)
    db2.rollback()
finally:
    db1.close()
    db2.close()

print("\n=== 6. 排队参数 ===")
check("步长 5 秒", cjs.ACCOUNT_QUEUE_STEP_SECONDS == 5)
check("上限 2 小时", cjs.ACCOUNT_QUEUE_MAX_SECONDS == 7200,
      f"→ {cjs.ACCOUNT_QUEUE_MAX_SECONDS//60} 分钟")

print("\n=== 7. 源码防线 ===")
import inspect
src = inspect.getsource(cjs.run)
check("没有「一块失败就 break」", "if stop_after_chunk:\n                break" not in src)
check("有 unknown_outcome_stop", "unknown_outcome_stop" in src)
check("有 start 推进（防死循环）", "start += COPY_BATCH_SIZE" in src)
check("有按账号的锁键", "claim-job-account:" in src)
check("有 queued_wait 阶段", "queued_wait" in src)

print(f"\n{'='*50}")
print(f"结果：{ok} 通过 / {fail} 失败")
sys.exit(1 if fail else 0)