"""已加入成品仓库（automation_result=False）的商品，自动化记录仍要认。

现场 2026-12-16：4 件（3611899492 / 3611899451 / 3611899382 / 3611899359）
`products.automation_result = false`（已加入成品仓库），重试这一件时
`finish_process` 的查询写死了 `Product.automation_result.is_(True)` → 查不到
→ 409「商品没有与当前版本匹配的妙手草稿读回核验」→ 前端把「已收到处理响应后
的报错」记成 needs_review → 界面出现「待核对」。

身份由 account_id + detail_id + shop_id 锁定；automation_result 只是
「这件商品在哪个仓库区」的标记，不能当「是不是这件商品」的判据。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from db.session import SessionLocal, init_db
from main import app
from models.account import Account
from models.image_job import ImageJob
from models.product import Product
from services import operator_service

API = "/api/v1"


@pytest.fixture(scope="module")
def client():
    init_db()
    instance = TestClient(app, raise_server_exceptions=False)
    yield instance
    instance.close()


@pytest.fixture(scope="module")
def setup(client):
    del client
    db = SessionLocal()
    try:
        teacher, teacher_token = operator_service.create(
            db, f"admitted-teacher-{uuid.uuid4().hex[:8]}",
            role=operator_service.ROLE_TEACHER)
        db.flush()
        account = Account(
            name="admitted-product-account", app_key="admitted-key",
            app_secret_enc="", owner_operator_id=teacher.id, status="active",
            shops="[]", is_default=False,
        )
        db.add(account)
        db.commit()
        return {"teacher_token": teacher_token, "teacher_id": teacher.id,
                "account_id": str(account.id)}
    finally:
        db.close()


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_run(client: TestClient, setup: dict[str, object], *,
               publish_enabled: bool = False,
               images_enabled: bool | None = None) -> dict:
    if images_enabled is None:
        images_enabled = publish_enabled
    detail_id = str(uuid.uuid4().int % 10**12)
    source_shop_id = str(uuid.uuid4().int % 10**12)
    settings = {"textEnabled": True, "imagesEnabled": images_enabled,
                "publishEnabled": publish_enabled}
    if publish_enabled:
        settings.update({"priceTemplateEnabled": True, "template": "Test template"})
    response = client.post(
        API + "/automation-runs",
        json={
            "accountId": setup["account_id"], "shopId": "22",
            "settings": settings,
            "items": [{"key": f"{detail_id}:{source_shop_id}",
                       "detailId": detail_id, "shopId": source_shop_id,
                       "title": "Admitted item"}],
        },
        headers=headers(str(setup["teacher_token"])),
    )
    assert response.status_code == 201, response.text
    return response.json()["run"]


def create_admitted_product(setup: dict[str, object], detail_id: str,
                            shop_id: str) -> Product:
    """已加入成品仓库的商品：automation_result=False。"""
    db = SessionLocal()
    try:
        product = Product(
            warehouse_key=f"admitted-product-{uuid.uuid4().hex}",
            account_id=int(setup["account_id"]), detail_id=detail_id,
            shop_id=shop_id, title="Admitted product", status="ready",
            automation_result=False, claimed=False, collected={}, payload={},
            draft_verified_revision=1,
            quality_review={"verifiedRevision": 1, "evidence": "test"},
        )
        db.add(product)
        db.commit()
        db.refresh(product)
        return product
    finally:
        db.close()


def test_admitted_product_can_record_process_result(client, setup):
    """已入仓商品（automation_result=False）重试后仍能记成功，不再 409。"""
    run = create_run(client, setup)
    item = run["items"][0]
    auth = headers(str(setup["teacher_token"]))
    assert client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/start", headers=auth,
    ).status_code == 200
    product = create_admitted_product(setup, item["detailId"], item["shopId"])
    processed = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/process-result",
        json={"status": "succeeded", "productId": str(product.id),
              "result": {"saved": True, "draftVerified": True,
                         "images": {"requested": 0, "submitted": 0, "failed": 0}}},
        headers=auth,
    )
    assert processed.status_code == 200, processed.text
    recorded = processed.json()["run"]["items"][0]
    assert recorded["processStatus"] == "succeeded"
    assert recorded["processReason"] == ""


def test_admitted_product_can_start_publish(client, setup):
    """已入仓商品处理完成后仍能进入发布（start_publish 不再因仓库区 409）。"""
    run = create_run(client, setup, publish_enabled=True)
    item = run["items"][0]
    auth = headers(str(setup["teacher_token"]))
    assert client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/start", headers=auth,
    ).status_code == 200
    product = create_admitted_product(setup, item["detailId"], item["shopId"])
    processed = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/process-result",
        json={"status": "succeeded", "productId": str(product.id),
              "result": {"saved": True, "draftVerified": True,
                         "images": {"requested": 0, "submitted": 0, "failed": 0}}},
        headers=auth,
    )
    assert processed.status_code == 200, processed.text
    started = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/publish-start",
        headers=auth,
    )
    assert started.status_code == 200, started.text
    assert started.json()["run"]["items"][0]["publishStatus"] == "running"


def test_admitted_product_can_resume_publish_after_images(client, setup):
    """图片跑完后续发：已入仓商品（automation_result=False）同样要认。"""
    run = create_run(client, setup, publish_enabled=True, images_enabled=True)
    item = run["items"][0]
    auth = headers(str(setup["teacher_token"]))
    assert client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/start", headers=auth,
    ).status_code == 200
    product = create_admitted_product(setup, item["detailId"], item["shopId"])
    processed = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/process-result",
        json={"status": "succeeded", "productId": str(product.id),
              "result": {"images": {"requested": 1, "submitted": 1, "failed": 0}}},
        headers=auth,
    )
    assert processed.status_code == 200, processed.text
    db = SessionLocal()
    try:
        db.add(ImageJob(id=uuid.uuid4().hex, product_id=product.id,
                        detail_id=item["detailId"], source="main", status="ready"))
        db.commit()
    finally:
        db.close()
    waiting = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/publish-result",
        json={"status": "needs_review", "reason": "images pending"}, headers=auth,
    )
    assert waiting.status_code == 200, waiting.text
    resumed = client.post(
        API + f"/automation-runs/{run['id']}/items/{item['id']}/resume-publish",
        headers=auth,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["run"]["items"][0]["publishStatus"] == "running"
