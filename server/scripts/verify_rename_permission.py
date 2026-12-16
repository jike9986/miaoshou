"""真实验证：非管理员（学员/老师）能否改名成功（2026-12-07）。

不用 mock：起真实 HTTP 请求打到本机 uvicorn，用数据库里真实的 operator token。
"""
import sys
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.operator import Operator
from services import operator_service

BASE = "http://127.0.0.1:8813/api/v1"

db = SessionLocal()
try:
    print("=== 各角色的 operator ===")
    for op in db.query(Operator).all()[:12]:
        role = operator_service.role_of(op)
        print(f"  id={op.id} name={op.name} role={role} enabled={op.enabled} "
              f"token={'有' if op.token else '无'}")

    # 找一个非管理员（member 或 teacher）
    target_op = None
    for op in db.query(Operator).all():
        if not op.enabled or not op.token:
            continue
        role = operator_service.role_of(op)
        if role in (operator_service.ROLE_MEMBER, operator_service.ROLE_TEACHER):
            target_op = op
            target_role = role
            break
    if target_op is None:
        print("\n没有可用的非管理员 token，跳过实际请求")
        sys.exit(0)

    print(f"\n=== 用非管理员 {target_op.name}（{target_role}）测试改名 ===")

    acc = db.query(Account).first()
    print(f"  目标账号: id={acc.id} 现名={acc.name}")
    new_name = f"{acc.name}"[:52] + "_T"
    if new_name == acc.name:
        new_name = acc.name[:52] + "_X"

    cmd = [
        "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
        "-X", "PATCH", f"{BASE}/auth/accounts/{acc.id}",
        "-H", f"Authorization: Bearer {target_op.token}",
        "-H", "Content-Type: application/json",
        "-d", json.dumps({"name": new_name}),
        "-m", "25",
    ]
    code = subprocess.run(cmd, capture_output=True, text=True, timeout=40).stdout.strip()
    print(f"  PATCH /auth/accounts/{acc.id} → HTTP {code}")
    print(f"  {'✓ 非管理员可以改名' if code == '200' else '✗ 仍被拦截'}")

    # 读回确认
    db.expire_all()
    acc2 = db.get(Account, acc.id)
    print(f"  库里现在的名字: {acc2.name}")

    # 改回去
    cmd_back = [
        "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
        "-X", "PATCH", f"{BASE}/auth/accounts/{acc.id}",
        "-H", f"Authorization: Bearer {target_op.token}",
        "-H", "Content-Type: application/json",
        "-d", json.dumps({"name": acc.name}),
        "-m", "25",
    ]
    code2 = subprocess.run(cmd_back, capture_output=True, text=True, timeout=40).stdout.strip()
    print(f"  改回原名 → HTTP {code2}")
    db.expire_all()
    print(f"  最终名字: {db.get(Account, acc.id).name}")
finally:
    db.close()