import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 12 件「有商品但未核验」的详情 ===")
    rows = c.execute("""
        select i.detail_id, i.product_id, i.process_status,
               left(coalesce(i.process_reason,''),40) reason,
               p.revision, p.draft_verified_revision,
               p.automation_images->>'completed' img_done,
               p.automation_images->>'queued' img_q
        from automation_run_items i
        join products p on p.id = i.product_id
        where i.run_id=%s and p.draft_verified_revision is null
        order by i.detail_id""", (RID,)).fetchall()
    print(f"{'detailId':<13}{'prodId':<8}{'状态':<13}{'rev':<5}{'验证rev':<8}{'图完成':<7}{'图排队':<6}原因")
    for r in rows:
        print(f"{r[0]:<13}{r[1]:<8}{r[2]:<13}{str(r[4]):<5}{str(r[5]):<8}"
              f"{str(r[6]):<7}{str(r[7]):<6}{r[3]}")

    print("\n=== 这 12 件的完整 process_reason ===")
    rows2 = c.execute("""
        select p.id, p.automation_images, i.process_reason
        from automation_run_items i join products p on p.id=i.product_id
        where i.run_id=%s and p.draft_verified_revision is null limit 3""", (RID,)).fetchall()
    for r in rows2:
        ai = r[1] if isinstance(r[1], dict) else {}
        print(f"\n  product={r[0]}")
        print(f"    reason: {r[2]}")
        print(f"    images: requested={ai.get('requested')} submitted={ai.get('submitted')} "
              f"failed={ai.get('failed')} completed={ai.get('completed')}")
        print(f"    image_reason: {str(ai.get('reason') or '')[:200]}")
finally:
    c.close()
