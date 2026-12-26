from __future__ import annotations
import contextlib
import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
logger = logging.getLogger(__name__)
PRUNABLE_DIRECTORIES = ("image-cache", "image-results")
PROTECTED_SUFFIXES = (".json", ".jsonl", ".lock", ".gitkeep", ".log")
_HASH_NAME = re.compile(r"([0-9a-f]{64})")
_HASH_EXTS = ("", ".png", ".jpg", ".webp", ".json", ".image")
def _protected_names(root: Path) -> set[str]:
    names: set[str] = set()
    if not root.is_dir():
        return names
    for record in root.glob("*.json*"):
        try:
            text = record.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _HASH_NAME.finditer(text):
            digest = match.group(1)
            for ext in _HASH_EXTS:
                names.add(f"{digest}{ext}")
    return names
def _candidates(root: Path, days: float, now: float) -> Iterator[tuple[Path, int]]:
    cutoff = now - days * 86400
    for directory in PRUNABLE_DIRECTORIES:
        base = root / directory
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime >= cutoff:
                    continue
                yield path, path.stat().st_size
            except OSError:
                continue
def human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
def survey(root: Path, days: float = 7.0) -> dict[str, Any]:
    now = time.time()
    protected = _protected_names(root)
    deletable: list[Path] = []
    spared: list[Path] = []
    deletable_bytes = 0
    spared_bytes = 0
    for path, size in _candidates(root, days, now):
        if path.name in protected:
            spared.append(path)
            spared_bytes += size
            continue
        deletable.append(path)
        deletable_bytes += size
    protected_root = [path for path in (root.glob("*") if root.is_dir() else [])
                      if path.is_file() and path.suffix in PROTECTED_SUFFIXES]
    return {
        "root": str(root),
        "olderThanDays": days,
        "protectedRootRecords": len(protected_root),
        "protectedNames": len(protected),
        "deletable": deletable,
        "deletableBytes": deletable_bytes,
        "deletableSize": human_size(deletable_bytes),
        "spared": spared,
        "sparedBytes": spared_bytes,
        "sparedSize": human_size(spared_bytes),
    }
def prune(root: Path, days: float = 7.0, *, confirm: bool = False) -> dict[str, Any]:
    if days < 0:
        raise ValueError("天数不能为负")
    report = survey(root, days)
    removed = 0
    freed = 0
    if confirm:
        for path in report["deletable"]:
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
        for directory in PRUNABLE_DIRECTORIES:
            base = root / directory
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*"), key=lambda p: len(p.parts),
                               reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    with contextlib.suppress(OSError):
                        path.rmdir()
        logger.info("运行时清理：删除 %s 个文件，释放 %s", removed, human_size(freed))
    return {
        "root": report["root"],
        "olderThanDays": days,
        "confirmed": confirm,
        "protectedRootRecords": report["protectedRootRecords"],
        "protectedNamesReferencedByRecords": report["protectedNames"],
        "deletableFiles": len(report["deletable"]),
        "deletableSize": report["deletableSize"],
        "sparedBecauseStillReferenced": len(report["spared"]),
        "sparedSize": report["sparedSize"],
        "removed": removed,
        "freedBytes": freed,
        "freed": human_size(freed),
    }
