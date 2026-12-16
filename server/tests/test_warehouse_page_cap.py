"""仓库列表每页条数：1000 必须保留（负责人 2026-12-15 否掉了收到 200 的方案）。

## 背景

「软件加载特别慢」的根因确实是 pageSize=1000：GET /api/v1/warehouse?pageSize=1000
一请求 0.93~1.0 秒（pageSize=20 只要 0.06~0.15 秒）：
  · 706 行 × 6 个 JSON 列 → psycopg json.loads 4278 次 ≈ 0.30 s，GIL 不释放；
  · serialize 706 次 ≈ 0.27 s；FastAPI 编码 ≈ 0.19 s。
单进程 uvicorn 的事件循环这一秒拿不到 GIL → 别的请求一起 +1 秒。

但负责人明确要「全选然后认领采集箱」（原话：怎么可能别选 1000 了）：
把每页条数收到 200 会让操作变麻烦，所以要保留 1000，
要解决的是「这 1 秒怎么不再拖慢别人」，不是把入口关掉。

这个文件只锁住「1000 保留」这个口径，防止哪天又被悄悄收掉。
"""
from __future__ import annotations

from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
REPO = SERVER.parent


def test_hard_cap_is_back_to_1000():
    from api.warehouse import PAGE_SIZE_HARD_CAP

    assert PAGE_SIZE_HARD_CAP == 1000


def test_frontend_page_size_options_keep_1000():
    page = REPO / "web" / "src" / "features" / "warehouse" / "WarehousePage.tsx"
    source = page.read_text(encoding="utf-8")
    line = next((ln for ln in source.splitlines()
                 if ln.startswith("const PAGE_SIZE_OPTIONS")), "")
    assert line, "PAGE_SIZE_OPTIONS 不见了"
    assert "1000" in line
