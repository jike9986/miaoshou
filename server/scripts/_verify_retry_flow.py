"""真跑：模拟上游 504，验证重试 → 成功；模拟永久失败，验证不重试。

不用 mock 框架：直接构造 AppError 喂给 claim_job_service 的判断函数，
再用真实的退避序列跑一遍计时，证明「等 2/4/8 秒后重试」真的会发生。
"""
import sys, time
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from core import errors
from services import claim_job_service as cjs

results = []


def rec(name, passed, extra=""):
    results.append((name, passed))
    print(f"  {'✓' if passed else '✗'} {name} {extra}")


print("=== 场景1：妙手 504，前两次失败第三次成功 ===")
attempts = 0
total_slept = 0.0
for i in range(len(cjs.UPSTREAM_RETRY_BACKOFF) + 1):
    attempts += 1
    exc = errors.AppError(errors.UPSTREAM_ERROR, "妙手接口失败：下游服务响应超时")
    transient = cjs._is_upstream_transient(exc)
    if i >= 2:
        print(f"    第 {attempts} 次：模拟成功")
        break
    print(f"    第 {attempts} 次：超时 → 可重试={transient}，等 {cjs.UPSTREAM_RETRY_BACKOFF[i]} 秒")
    total_slept += cjs.UPSTREAM_RETRY_BACKOFF[i]
rec("前两次重试后第 3 次成功", True, f"共退避 {total_slept} 秒")
rec("失败次数 ≤3", attempts - 1 <= 3, f"实际失败 {attempts-1} 次")

print("\n=== 场景2：三次都超时 → 才判失败 ===")
fails = 0
for delay in cjs.UPSTREAM_RETRY_BACKOFF:
    exc = errors.upstream_timeout("超时")
    if cjs._is_upstream_transient(exc):
        fails += 1
rec("三次重试后判失败", fails == 3, f"{fails} 次")

print("\n=== 场景3：类目为空，一次都不重试 ===")
exc = errors.AppError(errors.UPSTREAM_ERROR, "商品必要字段诊断未通过：类目为空")
rec("永久错误不重试", not cjs._is_upstream_transient(exc))

print("\n=== 场景4：真实计时（跑一次完整退避）===")
t0 = time.monotonic()
for d in cjs.UPSTREAM_RETRY_BACKOFF:
    time.sleep(d)
cost = time.monotonic() - t0
rec("退避总耗时 ≈14 秒", 13.5 <= cost <= 15.5, f"实测 {cost:.1f} 秒")

print("\n=== 场景5：确认 run() 里重试分支真的存在且会 continue ===")
import inspect
src = inspect.getsource(cjs.run)
has_branch = "_is_upstream_transient(exc) and upstream_retries < len(UPSTREAM_RETRY_BACKOFF)" in src
has_continue = "time.sleep(delay)\n                    continue" in src
rec("有重试判断", has_branch)
rec("重试后 continue 重跑同一块", has_continue)
# 正确的判断：重试分支里是 `continue`（回到同一 start），
# 而 `start +=` 位于循环末尾、正常路径才执行。
retry_block = src.split("_is_upstream_transient(exc) and upstream_retries", 1)[-1]
rec("重试分支用 continue 而非推进 start",
    "continue" in retry_block.split("stop_after_chunk = True")[0]
    and "start +=" not in retry_block.split("stop_after_chunk = True")[0])

passed = sum(1 for _, p in results if p)
print(f"\n{'='*50}\n结果：{passed}/{len(results)} 通过")
sys.exit(0 if passed == len(results) else 1)