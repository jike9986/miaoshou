import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 批次 clm_e1f30997a4c5 的完整 payload（看 claimOnly 做了什么）===")
    r = c.execute("""select settings, results, errors from batches
                     where id='clm_e1f30997a4c5'""").fetchone()
    st = r[0] if isinstance(r[0], dict) else {}
    req = st.get("request") or {}
    print(f"  请求参数: claimOnly={req.get('claimOnly')} forceRebuild={req.get('forceRebuild')}")
    print(f"  items 数={len(req.get('items') or [])}")
    if req.get("items"):
        print(f"  第一件: {json.dumps(req['items'][0], ensure_ascii=False)[:200]}")

    res = r[1] if isinstance(r[1], list) else []
    print(f"\n  results: {len(res)} 条")
    for x in res[:3]:
        print(f"    {json.dumps(x, ensure_ascii=False)[:200]}")

    print("\n=== 对照：16:00 那个批次也是同店，它成功了吗 ===")
    r2 = c.execute("""select id, status, json_array_length(detail_ids), settings
                      from batches where id='clm_9a08d7e8c1aa'""").fetchone()
    st2 = r2[3] if isinstance(r2[3], dict) else {}
    req2 = st2.get("request") or {}
    print(f"  {r2[0]} {r2[1]} {r2[2]}件 claimOnly={req2.get('claimOnly')}")
    ids2 = c.execute("select detail_ids from batches where id='clm_9a08d7e8c1aa'").fetchone()[0]
    print(f"  它的 detailId 示例: {ids2[:5]}")

    print("\n=== 这两批商品在 products 里吗 ===")
    r3 = c.execute("""
        select count(*) from products
        where detail_id = any(%s)""", (ids2[:20],)).fetchone()
    print(f"  16:00 批次的商品在 products: {r3[0]} 个")
finally:
    c.close()