"""严格按软件的真实 4 步流程批量处理，逐件报告耗时与错误。

软件怎么走（`自动化上品` 页面点的每一步）：
  ① POST /automation-runs                     建批次
  ② POST /automation-runs/{runId}/items/{id}/start   开始这一件
  ③ POST /collect-box/{detailId}/process      处理（文字+图片+写回妙手）
  ④ POST /automation-runs/{runId}/items/{id}/process-result  记结果

本脚本完全照这个顺序，不抄近路、不直接调 service ——
负责人原话：「必须按照软件是怎么走处理的就怎么弄」。

用法：
    python run_batch.py 10        # 处理前 10 件
    python run_batch.py 20 --skip 10   # 跳过前 10，再处理 20
"""
import argparse
import json
import os
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

warnings.filterwarnings("ignore")

TOKEN = os.environ.get("AOHUANG_TEST_TOKEN", "script-4bfc132a7d57feaf966f20b1643c280f")
BASE = os.environ.get("AOHUANG_BASE", "https://aohuang888.com/miaoshou-platform/api/v1")
ACCOUNT_ID = "12"
SHOP_ID = "19977183"
LANGUAGE = "ms"
PARALLEL = 5


def headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def check(name: str, r: httpx.Response) -> dict:
    if r.status_code >= 400:
        try:
            err = r.json().get("error") or {}
            msg = err.get("message") or r.text[:200]
            code = err.get("code") or ""
        except Exception:  # noqa: BLE001
            msg, code = r.text[:200], ""
        raise RuntimeError(f"{name} HTTP {r.status_code} {code}: {msg}")
    return r.json()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("count", type=int, help="处理多少件")
    ap.add_argument("--skip", type=int, default=0, help="跳过清单前 N 件")
    args = ap.parse_args()

    with open("/tmp/box_items.json", encoding="utf-8") as fh:
        pool = json.load(fh)
    targets = pool[args.skip:args.skip + args.count]
    if not targets:
        print("清单不够，先跑 fetch_box.py")
        return 1

    print(f"=== 本批 {len(targets)} 件（清单第 {args.skip+1}~{args.skip+len(targets)} 件）===\n")

    with httpx.Client(headers=headers(), timeout=1800, verify=False) as c:
        # ① 建批次
        run_body = {
            "accountId": ACCOUNT_ID,
            "shopId": SHOP_ID,
            "settings": {"textEnabled": True, "imagesEnabled": True,
                         "publishEnabled": False},
            "items": [{"detailId": t["detailId"], "shopId": t["shopId"] or SHOP_ID}
                      for t in targets],
        }
        run = check("①建批次", c.post(f"{BASE}/automation-runs", json=run_body))["run"]
        run_id = run["id"]
        item_by_detail = {i["detailId"]: i["id"] for i in run["items"]}
        print(f"① 批次 {run_id}  共 {len(run['items'])} 件\n")

    results: list[dict] = []

    def handle(target: dict) -> dict:
        did = str(target["detailId"])
        sid = str(target["shopId"] or SHOP_ID)
        item_id = item_by_detail.get(did)
        t0 = time.time()
        rec = {"detailId": did, "ok": False, "error": "", "seconds": 0.0}
        try:
            with httpx.Client(headers=headers(), timeout=1800, verify=False) as c:
                # ② 开始
                check("②开始", c.post(
                    f"{BASE}/automation-runs/{run_id}/items/{item_id}/start"))
                # ③ 处理
                body = {
                    "shopId": sid, "targetShopId": sid, "accountId": ACCOUNT_ID,
                    "language": LANGUAGE, "template": None, "save": True,
                    "processImages": True, "mainImageCount": 9, "skuImageCount": 9,
                    "detailImageCount": 9, "allowImageReview": True,
                    "itemConcurrency": PARALLEL, "commonCollectBoxDetailId": None,
                }
                processed = check("③处理", c.post(
                    f"{BASE}/collect-box/{did}/process", json=body))
                # ④ 记结果
                check("④记结果", c.post(
                    f"{BASE}/automation-runs/{run_id}/items/{item_id}/process-result",
                    json={"status": "succeeded", "productId": processed["product"]["id"],
                          "result": processed}))
            rec["ok"] = True
        except Exception as exc:  # noqa: BLE001
            rec["error"] = str(exc)[:200]
        rec["seconds"] = round(time.time() - t0, 1)
        return rec

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool_exec:
        futures = {pool_exec.submit(handle, t): t for t in targets}
        for fut in as_completed(futures):
            rec = fut.result()
            results.append(rec)
            flag = "OK  " if rec["ok"] else "FAIL"
            print(f"  {flag} {rec['detailId']}  {rec['seconds']:>5.1f}s"
                  + ("" if rec["ok"] else f"  {rec['error']}"))

    ok = sum(1 for r in results if r["ok"])
    print(f"\n{'='*64}")
    print(f"结果: {ok}/{len(results)} 通过")
    if ok != len(results):
        print("\n失败明细：")
        for r in results:
            if not r["ok"]:
                print(f"  {r['detailId']}: {r['error']}")
    with open("/tmp/batch_result.json", "w", encoding="utf-8") as fh:
        json.dump({"runId": run_id, "results": results}, fh, ensure_ascii=False, indent=2)
    return 0 if ok == len(results) else 2


if __name__ == "__main__":
    sys.exit(main())