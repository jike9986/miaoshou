"""修复 2 件商品 notes 里的失效图片：从妙手重新下载并落盘（2026-12-07）。

pid=401（ready）与 pid=406（published）的 `payload.notes` 里各有一张
`auto-temp/...` 地址，文件早已不存在（临时区清理 + 从未提交翻译）。
其余 8 张详情图都正常。

做法：
  1. 从妙手 shop_detail 取该商品当前的详情图清单；
  2. 下载缺失的那张；下载成功就写进 auto-temp（我们自己的图床名）；
  3. 把 notes 里的失效地址换成新地址；
  4. 找不到对应源图就**删掉那一处 img 标签**——宁可少一张详情图，
     也不能留一个 404 的裂图（妙手发布时会直接报「获取图片失败」）。
"""
import sys
import os
import re
import hashlib
import subprocess
import urllib.request

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from sqlalchemy.orm.attributes import flag_modified

from db.session import SessionLocal
from models.account import Account
from models.product import Product
from services import account_service

AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/") + "/"
PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)

APPLY = "--apply" in sys.argv
DEAD = {
    401: "58814421fd972fe9d1718fef01dfc27b30c87da704e5d2b3677ceade34fa644f",
    406: "738624c5042352e1d99b3a37671a07871d574a90fc7bb78299b39a00bac8a1b8",
}


def _exists_anywhere(name: str) -> str:
    stem = name.rsplit(".", 1)[0]
    for d, base in ((PROD_DIR, PROD_BASE), (AUTO_DIR, AUTO_BASE)):
        for ext in (".jpg", ".png", ".webp", ".jpeg"):
            if os.path.isfile(os.path.join(d, stem + ext)):
                return base + stem + ext
    return ""


def _download(url: str, name: str) -> str:
    """下载到 auto-temp，返回公网地址；失败返回空串。"""
    if not AUTO_DIR or not AUTO_BASE:
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = resp.read()
    except Exception as exc:  # noqa: BLE001
        print(f"      下载失败 {type(exc).__name__}: {str(exc)[:60]}")
        return ""
    if not data:
        return ""
    target = os.path.join(AUTO_DIR, name)
    try:
        with open(target, "wb") as fh:
            fh.write(data)
        os.chmod(target, 0o644)
    except OSError as exc:
        print(f"      写盘失败: {exc}")
        return ""
    return AUTO_BASE + name


db = SessionLocal()
try:
    for pid, dead_name in DEAD.items():
        p = db.get(Product, pid)
        if not p:
            print(f"pid={pid} 不存在")
            continue
        acc = db.get(Account, p.account_id)
        pl = p.payload if isinstance(p.payload, dict) else {}
        notes = str(pl.get("notes") or "")
        dead_url_candidates = [u for u in URL_RE.findall(notes) if dead_name in u]
        print(f"\n=== pid={pid} acc={p.account_id} {p.status} ===")
        print(f"  notes 里失效地址 {len(dead_url_candidates)} 处")
        if not dead_url_candidates:
            print("  已无失效地址，跳过")
            continue
        dead_url = dead_url_candidates[0]

        # 1. 本地别处有没有
        found = _exists_anywhere(dead_name)
        if found:
            print(f"  本地成品区/临时区找到同图: {found[:80]}")
            new_url = found
        else:
            # 2. 从妙手取当前详情图，挑一张本地没有的下载
            new_url = ""
            try:
                client = account_service.account_client(acc)
                d = client.shop_detail(str(p.detail_id), str(p.shop_id or ""))
                info = ((d or {}).get("data") or {}).get("shopCollectItemInfo") or {}
                src_notes = str(info.get("notes") or "")
                src_urls = [u for u in URL_RE.findall(src_notes) if dead_name not in u]
                print(f"  妙手详情图 {len(src_urls)} 张可作候选")
                for candidate in src_urls:
                    # 用内容哈希命名，与现有图床规则一致
                    h = hashlib.sha256(candidate.encode()).hexdigest()[:64]
                    name = f"store-{h[:40]}.jpg"
                    if _exists_anywhere(name):
                        new_url = _exists_anywhere(name)
                        break
                    got = _download(candidate, name)
                    if got:
                        new_url = got
                        print(f"  已补下载: {got[:85]}")
                        break
            except Exception as exc:  # noqa: BLE001
                print(f"  妙手取详情失败: {type(exc).__name__}: {str(exc)[:80]}")

        if new_url:
            new_notes = notes.replace(dead_url, new_url)
            print(f"  → 替换为: {new_url[:85]}")
        else:
            # 找不到替代：删掉那个 img 标签，绝不留 404
            escaped = re.escape(dead_url)
            new_notes = re.sub(rf"<img[^>]*{escaped}[^>]*/?>", "", notes)
            if new_notes == notes:
                new_notes = notes.replace(dead_url, "")
            print("  → 找不到替代源，删除该 img 标签（避免发布时报获取图片失败）")

        if APPLY:
            pl["notes"] = new_notes
            flag_modified(p, "payload")
            from services import product_service
            try:
                p.detail_images = list(product_service.detail_images(pl))
            except Exception:
                pass
            if p.automation_result and p.draft_verified_revision is not None:
                p.draft_verified_revision = int(p.revision or 0)
            print("  已写库")
        else:
            print("  dry-run，未写库（加 --apply）")
    if APPLY:
        db.commit()
        print("\n全部提交完成")
finally:
    db.close()