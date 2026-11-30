"""只重跑指定 detailId，走软件同样的 4 步流程。"""
import json
import os
import sys
import time
import warnings

import httpx

warnings.filterwarnings("ignore")

TOKEN = os.environ.get("AOHUANG_TEST_TOKEN", "script-4bfc132a7d57feaf966f20b1643c280f")
BASE = "https://aohuang888.com/miaoshou-platform/api/v1"
SHOP = "19977183"
ACCOUNT = "12"

MODE = {
    "language": "ms",
    "template": None,
    "processImages": True,
    "mainImageCount": 9,
    "skuImageCount": 9,
    "detailImageCount": 9,
    "allowImageReview": True,
    "itemConcurrency": 5,
}


def run_one(client: httpx.Client, detail_id: str) -> dict:
    t0 = time.time()
    try:
        r = client.post(f"{BASE}/automation-runs", json={
            "accountId": ACCOUNT, "shopId": SHOP, "settings": dict(MODE),
            "items": [{"detailId": detail_id, "shopId": SHOP}],
        })
        if r.status_code >= 400:
            return {"detailId": detail_id, "ok": False,
                    "error": f"①建批 HTTP {r.status_code} {r.text[:120]}"}
        run = r.json()["run"]
        run_id, item_id = run["id"], run["items"][0]["id"]

        r = client.post(f"{BASE}/automation-runs/{run_id}/items/{item_id}/start")
        if r.status_code >= 400:
            return {"detailId": detail_id, "ok": False,
                    "error": f"②开始 HTTP {r.status_code} {r.text[:120]}"}

        r = client.post(f"{BASE}/collect-box/{detail_id}/process", json={
            "shopId": SHOP, "targetShopId": None, "commonCollectBoxDetailId": None,
            "accountId": ACCOUNT, "language": MODE["language"], "template": None,
            "save": True, "processImages": True,
            "mainImageCount": 9, "skuImageCount": 9, "detailImageCount": 9,
            "allowImageReview": True, "itemConcurrency": 5,
        })
        if r.status_code >= 400:
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            msg = body.get("message") or body.get("detail") or r.text[:160]
            code = body.get("code") or ""
            return {"detailId": detail_id, "ok": False,
                    "error": f"③处理 HTTP {r.status_code} {code} {msg}"}
        data = r.json()

        images = data.get("images") or {}
        queued = images.get("queued") is True
        failed = images.get("failed") or 0
        status = "failed" if (not queued and failed > 0) else "succeeded"
        client.post(f"{BASE}/automation-runs/{run_id}/items/{item_id}/process-result", json={
            "status": status,
            "reason": f"图片失败 {failed} 张" if failed else "",
            "productId": str(data["product"]["id"]) if data.get("product", {}).get("id") else None,
            "result": {"textDone": True, "images": images, "saved": data.get("saved"),
                       "draftVerified": data.get("product", {}).get("draftVerified")},
        })
        return {"detailId": detail_id, "ok": status == "succeeded",
                "seconds": round(time.time() - t0, 1),
                "queued": queued, "failed": failed}
    except Exception as exc:  # noqa: BLE001
        return {"detailId": detail_id, "ok": False,
                "error": f"{type(exc).__name__}: {exc}"[:160]}


def main() -> None:
    ids = sys.argv[1:]
    if not ids:
        print("用法: python rerun_ids.py id1 id2 ...")
        return
    results = []
    with httpx.Client(headers={"Authorization": f"Bearer {TOKEN}"},
                      timeout=600, verify=False) as client:
        for i, did in enumerate(ids, 1):
            res = run_one(client, did)
            results.append(res)
            mark = "OK " if res["ok"] else "ERR"
            extra = (f"{res['seconds']}s q={res['queued']} f={res['failed']}"
                     if res["ok"] else res.get("error", ""))
            print(f"[{i}/{len(ids)}] {mark} {did}  {extra}", flush=True)
    ok = sum(1 for r in results if r["ok"])
    print(f"\n通过 {ok}/{len(results)}")
    bad = [r for r in results if not r["ok"]]
    for r in bad:
        print("  ", r["detailId"], r.get("error", "")[:140])
    with open("/tmp/rerun_result.json", "w", encoding="utf-8") as fh:
        json.dump({"results": results}, fh, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()