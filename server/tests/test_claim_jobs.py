from core import errors
from db.session import SessionLocal, init_db
from models.account import Account
from services import batch_service, claim_job_service


def test_large_job_is_scoped_and_stops_on_unknown(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="job-test", app_key="claim-job-test")
        other = Account(name="job-other", app_key="claim-job-other")
        db.add_all([account, other])
        db.commit()
        body = {"confirm": True, "claimOnly": True, "shopId": "1",
                "accountId": str(account.id),
                "items": [{"warehouseId": str(i)} for i in range(1, 355)]}
        batch = claim_job_service.create(db, body, account.id, None)
        db.commit()
        assert len(batch_service.items_of(db, batch.id)) == 354
        assert claim_job_service.list_jobs(db, other.id, 50)["total"] == 0
        try:
            claim_job_service.get(db, batch.id, other.id)
            raise AssertionError("cross-account access must fail")
        except errors.AppError as exc:
            assert exc.code == errors.NOT_FOUND
        calls = []

        def publish(_db, payload, **_kwargs):
            calls.append([item["warehouseId"] for item in payload["items"]])
            assert payload["forceRebuild"] is True
            if len(calls) == 2:
                raise RuntimeError("timeout")
            return {"claimedWarehouseIds": calls[-1], "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)
        # 口径（2026-12-07 起，2026-12-11 复核）：
        # 一块失败**不再中断整批** —— 「停止」的原意是防止在未知状态下重复
        # 提交造成重复草稿，而那个顾虑只对**当前这块**成立（这块的上游结果
        # 确实未知）。后面的块完全没碰过上游，没有理由不跑。
        # 所以 354 件会跑满 4 块（100+100+100+54），第 2 块记失败，其余照常。
        assert [len(call) for call in calls] == [100, 100, 100, 54]
        assert batch.status == "failed"
        assert [item.status for item in items] == (
            ["ok"] * 100 + ["failed"] * 100 + ["ok"] * 100 + ["ok"] * 54)
        assert batch.current_index == 354
        assert batch_service.list_batches(db, account.id)["total"] == 0
    finally:
        db.close()


def test_known_item_failures_map_by_warehouse_id_and_source_index_then_continue(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-partial-test", app_key="claim-partial-test")
        db.add(account)
        db.commit()
        body = {"confirm": True, "claimOnly": True, "shopId": "1",
                "accountId": str(account.id),
                "items": [{"warehouseId": str(i)} for i in range(1, 102)]}
        batch = claim_job_service.create(db, body, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            chunk = payload["items"]
            calls.append([item["warehouseId"] for item in chunk])
            if len(calls) == 1:
                succeeded = [value for value in calls[-1] if value not in {"3", "5"}]
                return {
                    "claimedWarehouseIds": succeeded,
                    "failures": [
                        {"warehouseId": "3", "reason": "详情图超过限制"},
                        {"sourceIndex": 4, "reason": "SKU规格重复"},
                    ],
                }
            return {"claimedWarehouseIds": calls[-1], "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert [len(call) for call in calls] == [100, 1]
        assert batch.status == "failed"
        assert batch.current_index == 101
        assert items[2].status == "failed"
        assert items[2].message == "详情图超过限制"
        assert items[4].status == "failed"
        assert items[4].message == "SKU规格重复"
        assert items[100].status == "ok"
        assert sum(item.status == "ok" for item in items) == 99
        assert sum(item.status == "failed" for item in items) == 2
    finally:
        db.close()


def test_legacy_aggregate_failure_receipt_keeps_later_chunks_running(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-legacy-partial-test",
                          app_key="claim-legacy-partial-test")
        db.add(account)
        db.commit()
        body = {"confirm": True, "claimOnly": True, "shopId": "1",
                "accountId": str(account.id),
                "items": [{"warehouseId": str(i)} for i in range(1, 102)]}
        batch = claim_job_service.create(db, body, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            chunk_ids = [item["warehouseId"] for item in payload["items"]]
            calls.append(chunk_ids)
            if len(calls) == 1:
                return {"claimedWarehouseIds": chunk_ids[:-1],
                        "failures": ["商品保存失败"]}
            return {"claimedWarehouseIds": chunk_ids, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert [len(call) for call in calls] == [100, 1]
        assert batch.status == "failed"
        assert batch.current_index == 101
        assert items[99].status == "failed"
        assert items[99].message == "商品保存失败"
        assert items[100].status == "ok"
    finally:
        db.close()


def test_unconfirmed_collect_box_result_marks_item_and_keeps_running(monkeypatch):
    """单件「采集箱还没确认到」只记那一件，整批继续跑（2026-12-26 口径）。

    旧口径是整批停住（剩下 84 件 pending），现场界面上就是
    「部分失败 700/784 · 失败 4」。负责人要求「不要报错，一次认领完」。
    现在：唯一缺失 + 唯一失败 = 映射明确 → 记这一件 failed，后面的块照跑。
    """
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-unknown-result-test",
                          app_key="claim-unknown-result-test")
        db.add(account)
        db.commit()
        body = {"confirm": True, "claimOnly": True, "shopId": "1",
                "accountId": str(account.id),
                "items": [{"warehouseId": str(i)} for i in range(1, 102)]}
        batch = claim_job_service.create(db, body, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            chunk_ids = [item["warehouseId"] for item in payload["items"]]
            calls.append(chunk_ids)
            if len(calls) == 1:
                return {
                    "claimedWarehouseIds": chunk_ids[:-1],
                    "failures": [{"stage": "collect_box_verify",
                                  "detailId": "new-draft",
                                  "reason": "已提交，但采集箱尚未确认到该商品"}],
                }
            return {"claimedWarehouseIds": chunk_ids, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert [len(call) for call in calls] == [100, 1]
        assert batch.status == "failed"
        assert batch.current_index == 101
        assert [item.status for item in items[:99]] == ["ok"] * 99
        assert items[99].status == "failed"
        assert "结果未知" in items[99].message
        assert items[100].status == "ok"
    finally:
        db.close()


def test_mapped_but_uncertain_failure_keeps_running_next_chunk(monkeypatch):
    """单件「结果未知」（certain=False）不再掐断整批（2026-12-26）。

    现场（clm_7e3eb01f401a）：784 件跑到 600 块时妙手抖了 60 秒，4 件写入
    失败（RemoteProtocolError / 连不上）→ 旧逻辑整批停 → 84 件 pending。
    现在这 4 件只记自己 failed（文案带「结果未知，请先核对采集箱」），
    后面的块继续跑完；续跑时载体 ID 已落库，复用同一个草稿，不会多建。
    """
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-unknown-item-test",
                          app_key="claim-unknown-item-test")
        db.add(account)
        db.commit()
        batch = claim_job_service.create(db, {
            "confirm": True, "claimOnly": True, "shopId": "1",
            "accountId": str(account.id),
            "items": [{"warehouseId": str(i)} for i in range(1, 102)],
        }, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            calls.append(payload["items"])
            chunk = [item["warehouseId"] for item in payload["items"]]
            if len(calls) == 1:
                return {"claimedWarehouseIds": chunk[:-1], "failures": [{
                    "warehouseId": chunk[-1], "certain": False,
                    "reason": "妙手接口超时",
                }]}
            return {"claimedWarehouseIds": chunk, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert len(calls) == 2
        assert [item["warehouseId"] for item in calls[1]] == ["101"]
        assert batch.status == "failed"
        assert batch.current_index == 101
        assert items[99].status == "failed"
        assert "结果未知" in items[99].message
        assert items[100].status == "ok"
    finally:
        db.close()


def test_legacy_failure_with_multiple_unmapped_items_stops_job(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-ambiguous-legacy-test",
                          app_key="claim-ambiguous-legacy-test")
        db.add(account)
        db.commit()
        body = {"confirm": True, "claimOnly": True, "shopId": "1",
                "accountId": str(account.id),
                "items": [{"warehouseId": str(i)} for i in range(1, 102)]}
        batch = claim_job_service.create(db, body, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            chunk_ids = [item["warehouseId"] for item in payload["items"]]
            calls.append(chunk_ids)
            if len(calls) == 1:
                return {"claimedWarehouseIds": chunk_ids[:-2],
                        "failures": ["商品保存失败"]}
            return {"claimedWarehouseIds": chunk_ids, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert [len(call) for call in calls] == [100]
        assert batch.status == "failed"
        assert batch.current_index == 100
        assert [item.status for item in items[:98]] == ["ok"] * 98
        assert [item.status for item in items[98:100]] == ["failed"] * 2
        assert all("结果未知" in item.message for item in items[98:100])
        assert items[100].status == "pending"
    finally:
        db.close()


def test_failure_identity_mismatch_is_unknown():
    chunk = [{"warehouseId": str(value)} for value in range(1, 4)]
    result = {
        "claimedWarehouseIds": ["1", "2"],
        "failures": [{"warehouseId": "3", "sourceIndex": 1,
                      "reason": "详情图超过限制"}],
    }

    succeeded, messages, known = claim_job_service._claim_chunk_outcome(result, chunk)

    assert succeeded == {"1", "2"}
    assert messages == {}
    assert known is False


def test_mapped_uncertain_failure_is_known_outcome_so_batch_continues():
    """能定位到具体商品的「结果未知」不再整批停（2026-12-26）。"""
    chunk = [{"warehouseId": str(value)} for value in range(1, 4)]
    result = {
        "claimedWarehouseIds": ["1", "2"],
        "failures": [{"warehouseId": "3", "certain": False,
                      "reason": "请求妙手接口失败：RemoteProtocolError"}],
    }

    succeeded, messages, known = claim_job_service._claim_chunk_outcome(result, chunk)

    assert succeeded == {"1", "2"}
    assert messages == {
        "3": "结果未知，请先核对采集箱：请求妙手接口失败：RemoteProtocolError"}
    assert known is True, "定位到具体商品的未知失败只算那一件，不能停整批"


def test_unmapped_uncertain_failure_still_stops():
    """定位不到具体商品的未知失败仍然整批停（说不清，不能瞎跑）。"""
    chunk = [{"warehouseId": str(value)} for value in range(1, 4)]
    result = {
        "claimedWarehouseIds": ["1"],
        "failures": [{"certain": False, "reason": "妙手接口超时"}],
    }

    succeeded, messages, known = claim_job_service._claim_chunk_outcome(result, chunk)

    assert succeeded == {"1"}
    assert messages == {}
    assert known is False


def test_mixed_failure_receipt_preserves_mapped_reason_and_stops_job(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="claim-mixed-failure-test",
                          app_key="claim-mixed-failure-test")
        db.add(account)
        db.commit()
        batch = claim_job_service.create(db, {
            "confirm": True, "claimOnly": True, "shopId": "1",
            "accountId": str(account.id),
            "items": [{"warehouseId": str(i)} for i in range(1, 102)],
        }, account.id, None)
        db.commit()
        calls = []

        def publish(_db, payload, **_kwargs):
            chunk_ids = [item["warehouseId"] for item in payload["items"]]
            calls.append(chunk_ids)
            if len(calls) == 1:
                return {
                    "claimedWarehouseIds": chunk_ids[:-2],
                    "failures": [
                        {"warehouseId": chunk_ids[-2], "reason": "详情图超过限制"},
                        "上游返回了无法匹配到商品的错误",
                    ],
                }
            return {"claimedWarehouseIds": chunk_ids, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)
        db.expire_all()
        items = batch_service.items_of(db, batch.id)

        assert [len(call) for call in calls] == [100]
        assert items[98].status == "failed"
        assert items[98].message == "详情图超过限制"
        assert items[99].status == "failed"
        assert "结果未知" in items[99].message
        assert items[100].status == "pending"
    finally:
        db.close()


def test_recovery_is_opt_in_and_never_retries(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account = Account(name="recovery-test", app_key="claim-recovery-test")
        db.add(account)
        db.commit()
        batch = claim_job_service.create(db, {
            "confirm": True, "shopId": "1", "items": [
                {"warehouseId": "1"}, {"warehouseId": "2"}, {"warehouseId": "3"},
            ],
        }, account.id, None)
        items = batch_service.items_of(db, batch.id)
        batch.status = "running"
        batch.current_index = 1
        batch.results = [{"detailId": "1", "status": "ok"}]
        items[0].status = "ok"
        items[1].status = "running"
        db.commit()
        # 2026-11-25 语义反转：原来必须显式设 "1" 才恢复，而生产上这个变量
        # 从来没人设过 —— 结果进程重启后卡住的认领批次永远收不了尾，
        # 界面上「认领中」挂 19 小时、还不能重新认领。
        # 现在默认就恢复（单 worker 部署），只有显式设 "0" 才跳过。
        monkeypatch.delenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER", raising=False)
        assert claim_job_service.recover_interrupted_on_startup() == 1
        # 关掉开关时不恢复：多 worker 部署会互相把对方的任务误判成中断
        monkeypatch.setenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER", "0")
        assert claim_job_service.recover_interrupted_on_startup() == 0
        monkeypatch.delenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER", raising=False)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)
        assert batch.status == "failed"
        assert batch.current_index == 2
        assert [item.status for item in items] == ["ok", "failed", "pending"]
        assert "结果未知" in items[1].message
        assert claim_job_service.recover_interrupted_on_startup() == 0
    finally:
        db.close()
