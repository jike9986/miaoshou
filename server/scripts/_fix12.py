import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 12 件的完整状态（判断能否直接补写回）===")
    rows = c.execute("""
        select p.id pid, p.detail_id, p.revision, p.draft_verified_revision,
               p.status, p.automation_result,
               p.automation_images->>'completed' cplt,
               p.automation_images->>'requested' req,
               p.automation_images->>'submitted' sub,
               p.automation_images->>'failed' fail,
               (select count(*) from image_jobs j
                where j.product_id = p.id and j.status in ('failed','unknown')) bad_jobs,
               (select count(*) from image_jobs j
                where j.product_id = p.id and j.status = 'ready') ok_jobs
        from automation_run_items i
        join products p on p.id = i.product_id
        where i.run_id=%s and p.draft_verified_revision is null
        order by p.id""", (RID,)).fetchall()
    print(f"{'pid':<6}{'detailId':<13}{'rev':<5}{'状态':<8}{'自动化':<7}{'图完成':<7}"
          f"{'提交':<6}{'失败job':<8}{'成功job':<8}")
    for r in rows:
        print(f"{r[0]:<6}{r[1]:<13}{r[2]:<5}{r[4]:<8}{str(r[5]):<7}{str(r[6]):<7}"
              f"{str(r[8]):<6}{r[10]:<8}{r[11]:<8}")

    print("\n=== 这些商品的 image_jobs 明细（最后 1 个失败的是哪个）===")
    rows2 = c.execute("""
        select j.product_id, j.source, j.status, left(coalesce(j.message,''),40),
               j.source_url
        from image_jobs j
        where j.product_id in (
            select p.id from automation_run_items i join products p on p.id=i.product_id
            where i.run_id=%s and p.draft_verified_revision is null)
          and j.status in ('failed','unknown')
        order by j.product_id limit 15""", (RID,)).fetchall()
    for r in rows2:
        print(f"  pid={r[0]} source={r[1]:<7} {r[2]:<8} {r[3]}")
        print(f"      url={str(r[4])[:90]}")
finally:
    c.close()
