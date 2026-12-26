from __future__ import annotations
from typing import Any
from sqlalchemy.orm import Session
from models.account import Account
from models.account_binding import AccountBinding
from models.operator import Operator
from services import operator_service
def student_miaoshou_bindings(db: Session) -> dict[str, list[dict[str, Any]]]:
    rows = (
        db.query(Operator, AccountBinding, Account)
        .outerjoin(AccountBinding, AccountBinding.operator_id == Operator.id)
        .outerjoin(Account, Account.id == AccountBinding.account_id)
        .order_by(Operator.id.asc(), Account.id.asc())
        .all()
    )
    summaries: dict[str, list[dict[str, Any]]] = {}
    for operator, binding, account in rows:
        if operator_service.role_of(operator) != operator_service.ROLE_MEMBER:
            continue
        bound = binding is not None and account is not None
        if not bound:
            summaries.setdefault(str(operator.id), [])
            continue
        app_id_hint = f"…{(account.app_key or '')[-4:]}" if account.app_key else None
        secret_suffix = (account.secret_hint or "")[-4:]
        summaries.setdefault(str(operator.id), []).append({
            "linked": True,
            "appIdHint": app_id_hint,
            "secretHint": f"…{secret_suffix}" if secret_suffix else None,
            "status": account.status or "unknown",
            "boundAt": binding.bound_at,
        })
    return summaries
