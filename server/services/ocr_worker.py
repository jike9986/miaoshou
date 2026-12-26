from __future__ import annotations
import json
import sys
from pathlib import Path
_SERVER_ROOT = Path(__file__).resolve().parent.parent
if str(_SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(_SERVER_ROOT))
def main() -> int:
    raw = sys.stdin.buffer.read()
    try:
        paths = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return 2
    if not isinstance(paths, list):
        return 2
    out: dict[str, str | dict] = {}
    try:
        from services.image_review_service import _rapidocr_engine
        engine = _rapidocr_engine()
    except Exception as exc:  # noqa: BLE001 - 引擎起不来就整体报错
        print(f"OCR 引擎加载失败：{exc}", file=sys.stderr)
        return 3
    for item in paths:
        path = str(item)
        try:
            result = engine(path)
            lines = [str(t) for t in (getattr(result, "txts", None) or [])
                     if str(t).strip()]
            out[path] = {"text": "\n".join(lines), "lines": lines}
            del result
        except Exception as exc:  # noqa: BLE001 - 单张失败记空文本
            out[path] = {"text": "", "lines": [], "error": type(exc).__name__}
    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
