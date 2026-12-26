from __future__ import annotations  # noqa: I001
from fastapi import APIRouter, Depends
from api import (
    auth,
    automation_runs,
    batch,
    carrier,
    claim_jobs,
    categories,
    collect_box,
    common_box,
    groups,
    images,
    mcp,
    purchase,
    operators,
    publish,
    publish_jobs,
    schedules,
    shops,
    size_charts,
    sync,
    system,
    titles,
    warehouse,
    words,
)
from api.deps import (
    current_operator,
    require_password_change_complete,
    require_token,
    track_client,
)
API_PREFIX = "/api/v1"
router = APIRouter()
_guarded = APIRouter(dependencies=[
    Depends(require_token), Depends(current_operator),
    Depends(require_password_change_complete),
])
router.dependencies.append(Depends(track_client))
for _module in (auth, automation_runs, shops, collect_box, warehouse, groups, categories,
                images, publish, publish_jobs, schedules, words, carrier,
                size_charts, titles, sync, batch, claim_jobs, common_box, mcp, purchase):
    _guarded.include_router(_module.router)
_guarded.include_router(words.alias_router)
router.include_router(operators.router)
router.include_router(operators.audit_router)
router.include_router(system.health_router)
router.include_router(auth.login_router)
router.include_router(_guarded)
router.include_router(system.router, dependencies=[
    Depends(require_token), Depends(current_operator),
    Depends(require_password_change_complete),
])
def health_aliases() -> list[str]:
    return [f"{API_PREFIX}/system/health", "/api/system/health"]
__all__ = ["router", "API_PREFIX", "health_aliases"]
