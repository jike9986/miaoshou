import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 这个批次 100 件对应的商品，有多少进了 automation_result=true ===")
    r = c.execute("""
        select count(*) from products p
        where p.automation_result is true
          and p.id in (select product_id from automation_run_items
                       where run_id=%s and product_id is not null)""", (RID,)).fetchone()
    print(f"  automation_result=true 的: {r[0]}")

    print("\n=== 100 件对应的商品状态分布 ===")
    rows = c.execute("""
        select coalesce(p.status,'(无商品)') st, count(*)
        from automation_run_items i
        left join products p on p.id = i.product_id
        where i.run_id=%s group by 1 order by 2 desc""", (RID,)).fetchall()
    for x in rows:
        print(f"  {x[0]}: {x[1]}")

    print("\n=== 关键：draft_verified_revision vs revision（决定是否显示）===")
    rows = c.execute("""
        select
          case when p.draft_verified_revision is null then 'null(不显示)'
               when p.draft_verified_revision = p.revision then '相等(显示)'
               else '不等(不显示)' end k,
          count(*)
        from automation_run_items i
        join products p on p.id = i.product_id
        where i.run_id=%s group by 1 order by 2 desc""", (RID,)).fetchall()
    for x in rows:
        print(f"  {x[0]}: {x[1]}")

    print("\n=== 商品是否还有未完成的图片任务 ===")
    rows = c.execute("""
        select
          case when p.automation_images->>'queued' = 'true' then '图片还在排队'
               when coalesce((p.automation_images->>'completed')::bool, true) = false then '图片未完成'
               else '图片已完成' end k,
          count(*)
        from automation_run_items i
        join products p on p.id = i.product_id
        where i.run_id=%s group by 1 order by 2 desc""", (RID,)).fetchall()
    for x in rows:
        print(f"  {x[0]}: {x[1]}")

    print("\n=== 按 item 状态 × 商品能否显示 ===")
    rows = c.execute("""
        select i.process_status,
               case when p.id is null then '无商品'
                    when p.automation_result is not true then '非自动化结果'
                    when p.draft_verified_revision is null then '未核验'
                    when p.draft_verified_revision <> p.revision then 'revision不符'
                    else '可显示' end k,
               count(*)
        from automation_run_items i
        left join products p on p.id = i.product_id
        where i.run_id=%s group by 1,2 order by 1,3 desc""", (RID,)).fetchall()
    for x in rows:
        print(f"  {x[0]:<13} | {x[1]:<14} | {x[2]}")

    print("\n=== 全局：自动化结果页应显示多少 ===")
    r = c.execute("""
        select count(*) from products p
        where p.automation_result is true and p.status is distinct from 'archived'
          and p.draft_verified_revision is not null
          and p.draft_verified_revision = p.revision""").fetchone()
    print(f"  按 list_automation_results 的口径（简版）: {r[0]}")
finally:
    c.close()
