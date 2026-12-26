from __future__ import annotations
import multiprocessing
import os
import sys
if __name__ == "__main__":
    multiprocessing.freeze_support()
    if getattr(sys, "frozen", False) and not os.environ.get("AOHUANG_DATA_DIR"):
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        os.environ["AOHUANG_DATA_DIR"] = os.path.join(local, "aohuang-desktop")
    import uvicorn
    from core.config import get_settings
    from main import pick_port
    settings = get_settings()
    host = settings.listen_host
    port = pick_port(host)
    uvicorn.run("main:app", host=host, port=port, log_level="info")
