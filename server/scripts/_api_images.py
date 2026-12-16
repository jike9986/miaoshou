import sys
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from core.utils import now_ts
from db.session import SessionLocal
from models.account import Account
from models.operator import Operator
from models.product import Product
from services import warehouse_service

db = SessionLocal()
try:
    # 复刻前端 useWarehouseList 的调用：page=1 pageSize=100 accountId=12
    acc = db.get(Account, 12)
    print(f"账号 12 = {acc.name}")
    query = warehouse_service.active_query(db).filter(Product.status == "ready")
    total = query.count()
    rows = query.order_by(Product.saved_at.desc(), Product.id.desc()).limit(24).all()
    print(f"ready 总数: {total}")
    print("")
    print("=== 接口返回的前 8 件的图片地址 + 实测 ===")
    for p in rows[:8]:
        body = warehouse_service.serialize(p)
        thumb = str(body.get("imageThumb") or "")
        image = str(body.get("image") or "")
        code_t = code_i = "?"
        if thumb:
            code_t = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                     "-w", "%{http_code}", thumb],
                                    capture_output=True, text=True, timeout=20).stdout.strip()
        if image:
            code_i = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                     "-w", "%{http_code}", image],
                                    capture_output=True, text=True, timeout=20).stdout.strip()
        print(f"  pid={body['id']} thumb={code_t} image={code_i}")
        if code_t != "200":
            print(f"      thumb URL: {thumb}")
        if code_i != "200":
            print(f"      image URL: {image}")
finally:
    db.close()