import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 现在还有多少商品占着图片名额（running/queued）===")
    r = c.execute("""
        select count(*) from products
        where automation_images->>'queued' = 'true'
           or automation_images->>'running' = 'true'""").fetchone()
    print(f"  占用中: {r[0]}")

    print("\n=== 这 12 件的 queued/running 标记现状 ===")
    rows = c.execute("""
        select p.id, p.automation_images->>'queued' q,
               p.automation_images->>'running' r,
               p.automation_images->>'completed' c,
               (select count(*) from image_jobs j
                where j.product_id=p.id and j.status='ready') ready,
               (select count(*) from image_jobs j
                where j.product_id=p.id) total_jobs
        from automation_run_items i join products p on p.id=i.product_id
        where i.run_id=%s and p.draft_verified_revision is null
        order by p.id""", (RID,)).fetchall()
    print(f"{'pid':<6}{'queued':<8}{'running':<9}{'completed':<11}{'ready':<7}{'jobs':<6}")
    for x in rows:
        print(f"{x[0]:<6}{str(x[1]):<8}{str(x[2]):<9}{str(x[3]):<11}{x[4]:<7}{x[5]:<6}")

    print("\n=== 这 12 件的图片是否都已经翻译完（ready 占比）===")
    ok = 0
    for x in rows:
        if x[5] and x[4] >= x[5] - 1:   # 允许 1 张失败
            ok += 1
    print(f"  ready >= total-1 的: {ok}/{len(rows)}  → 这些可以直接补写回")
finally:
    c.close()
