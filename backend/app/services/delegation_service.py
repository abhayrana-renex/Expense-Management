"""Delegation matrix per expense head: how far HOD / CFO / MD may approve each head.

A cell is never edited in place: a change deactivates the live row and adds a new one, and
writes one audit entry with the before / after of the head. Who the approver is at a level
comes from the department's approval rule (see routing_service).
"""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import Principal
from app.core.errors import AppError, not_found
from app.models import ApprovalLevel, ExpenseHeadLimit, ExpenseType, User
from app.schemas.masters import DelegationIn
from app.services import audit_service

ON_ROUTE = ("LIMIT", "ACTUAL", "POLICY")


@dataclass(frozen=True)
class Cell:
    mode: str  # LIMIT / ACTUAL / POLICY / NIL / NA
    amount: Decimal | None = None
    basis: str | None = None  # policy wording as written on the sheet


def inr(value: Decimal) -> str:
    """Indian digit grouping: 1250000 -> 12,50,000 (paise only when there are any)."""
    q = Decimal(value).quantize(Decimal("0.01"))
    whole, paise = divmod(q, 1)
    digits = str(int(whole))
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join(([head] if head else []) + groups + [tail])
    return f"{text}.{int(paise * 100):02d}" if paise else text


def basis_text(cell: ExpenseHeadLimit) -> str:
    """How far a level may approve this head, in the sheet's words."""
    if cell.mode == "LIMIT" and cell.limit_amount is not None:
        return f"Up to ₹{inr(cell.limit_amount)}"
    if cell.mode == "ACTUAL":
        return "Actual (any amount)"
    if cell.mode == "POLICY":
        return cell.basis_text or "As per policy"
    return cell.mode


def parse_cell(raw: object) -> Cell:
    """A sheet cell: 25,000 / 1,00,000 / Actual(s) / NIL / NA / As per Policy ..."""
    if isinstance(raw, int | float | Decimal) and not isinstance(raw, bool):
        amount = Decimal(str(raw))
        if amount <= 0:
            raise ValueError(f"limit must be above zero, got {raw}")
        return Cell("LIMIT", amount.quantize(Decimal("0.01")))
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    low = text.lower().rstrip(".")
    if not low:
        raise ValueError("empty cell")
    if low == "nil":
        return Cell("NIL")
    if low in ("na", "n/a", "n.a"):
        return Cell("NA")
    if low in ("actual", "actuals"):
        return Cell("ACTUAL")
    if low.startswith("as per"):
        return Cell("POLICY", basis=text[:100])
    number = re.sub(r"(?i)^(rs\.?|inr|₹)\s*", "", text).replace(",", "")
    try:
        amount = Decimal(number)
    except InvalidOperation:
        raise ValueError(f"not a limit, Actual, NIL, NA or 'As per ...': {text!r}") from None
    if amount <= 0:
        raise ValueError(f"limit must be above zero, got {text!r}")
    return Cell("LIMIT", amount.quantize(Decimal("0.01")))


def check_order(cells: list[tuple[ApprovalLevel, Cell]]) -> None:
    """Limits must rise with the level: a CFO limit below the HOD's would never be used."""
    last: tuple[ApprovalLevel, Decimal] | None = None
    for level, cell in sorted(cells, key=lambda lc: lc[0].rank):
        if cell.mode != "LIMIT" or cell.amount is None:
            continue
        if last is not None and cell.amount <= last[1]:
            raise ValueError(
                f"{level.name} limit {inr(cell.amount)} must be above "
                f"{last[0].name} limit {inr(last[1])}"
            )
        last = (level, cell.amount)


def _show(cell: ExpenseHeadLimit | Cell | None) -> str | None:
    if cell is None:
        return None
    if isinstance(cell, Cell):
        mode, amount, basis = cell.mode, cell.amount, cell.basis
    else:
        mode, amount, basis = cell.mode, cell.limit_amount, cell.basis_text
    if mode == "LIMIT":
        return str(amount)
    return basis if mode == "POLICY" and basis else mode


def set_limits(
    db: Session,
    actor: User | None,
    head: ExpenseType,
    cells: list[tuple[ApprovalLevel, Cell]],
    source: str,
) -> bool:
    """Make these the live cells of the head (levels not given are left as they are).
    Returns True when anything changed. The caller commits."""
    check_order(_merged(head, cells))
    live = {c.level_id: c for c in head.limits}
    before, after = {}, {}
    for level, cell in cells:
        old = live.get(level.id)
        if old is not None and _show(old) == _show(cell):
            continue
        before[level.code], after[level.code] = _show(old), _show(cell)
        if old is not None:
            old.is_active = False
            db.flush()  # the partial unique index allows one live cell per level
        db.add(
            ExpenseHeadLimit(
                expense_type_id=head.id,
                level_id=level.id,
                mode=cell.mode,
                limit_amount=cell.amount,
                basis_text=cell.basis,
                created_by_id=actor.id if actor else None,
            )
        )
    if not after:
        return False
    db.flush()
    audit_service.record(
        db,
        "EXPENSE_HEAD_LIMITS_CHANGED",
        "expense_types",
        head.id,
        actor=actor,
        details={"head": head.name, "source": source, "before": before, "after": after},
    )
    db.expire(head, ["limits"])
    return True


def _merged(head: ExpenseType, cells: list[tuple[ApprovalLevel, Cell]]) -> list:
    given = {level.id for level, _ in cells}
    kept = [
        (c.level, Cell(c.mode, c.limit_amount, c.basis_text))
        for c in head.limits
        if c.level_id not in given
    ]
    return kept + cells


def update(db: Session, actor: Principal, type_id: int, data: DelegationIn) -> ExpenseType:
    head = db.get(ExpenseType, type_id)
    if head is None:
        raise not_found("Expense head")
    ids = [c.level_id for c in data.limits]
    if len(set(ids)) != len(ids):
        raise AppError(422, "VALIDATION_ERROR", "Each approval level may appear only once")
    levels = {
        lv.id: lv
        for lv in db.execute(select(ApprovalLevel).where(ApprovalLevel.id.in_(ids))).scalars()
    }
    missing = [i for i in ids if i not in levels or not levels[i].is_active]
    if missing:
        raise AppError(422, "VALIDATION_ERROR", f"Unknown or inactive approval level(s): {missing}")
    cells = [
        (
            levels[c.level_id],
            Cell(c.mode, c.limit_amount, c.basis_text if c.mode == "POLICY" else None),
        )
        for c in data.limits
    ]
    try:
        set_limits(db, actor.user, head, cells, "portal")
    except ValueError as err:
        raise AppError(422, "VALIDATION_ERROR", str(err)) from None
    db.commit()
    db.expire_all()
    return db.get(ExpenseType, type_id)
