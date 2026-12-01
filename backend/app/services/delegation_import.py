"""Import the company's delegation sheet (.xlsx or .csv) as expense heads + their matrix.

    python -m app.cli import-delegation imports/<file>.xlsx                 (dry run)
    python -m app.cli import-delegation imports/<file>.xlsx --apply         (write)
    ... --deactivate-others   also deactivate active heads that are not on the sheet

Layout read (the sheet as finance keeps it):
    S No | Item | <level 1> | <level 2> | <level 3>        header row ("Item" marks it)
    A. Utility Expenses                                   section row
    1    | Electricity Expenses | 25,000 | 50,000 | Actual item row
The value columns after "Item" map, in order, to --levels (default L1,L2,L3 = HOD, CFO, MD).
Heads are matched by name (case-insensitive); a new head gets code <section>-<s no>, e.g.
A-01. Everything is audited; nothing is deleted. Keep the sheet itself in backend/imports/
(gitignored).
"""

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ApprovalLevel, ExpenseType, User
from app.services import audit_service
from app.services.delegation_service import Cell, check_order, inr, parse_cell, set_limits

SECTION_RE = re.compile(r"^([A-Z])\s*[.)]\s*(.+)$")


@dataclass
class HeadRow:
    section: str
    group: str
    s_no: int
    name: str
    raw: list[object]
    line: int
    cells: list[Cell] = field(default_factory=list)


def read_rows(path: Path) -> list[list[object]]:
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            return [list(r) for r in csv.reader(fh)]
    raise ValueError(f"{path.name}: use an .xlsx or .csv file")


def _text(v: object) -> str:
    return re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""


def parse(rows: list[list[object]], n_levels: int) -> list[HeadRow]:
    header = next(
        (i for i, r in enumerate(rows) if any(_text(c).lower() == "item" for c in r)), None
    )
    if header is None:
        raise ValueError("No header row with an 'Item' column")
    item_col = next(j for j, c in enumerate(rows[header]) if _text(c).lower() == "item")
    sno_col = item_col - 1
    value_cols = [j for j, c in enumerate(rows[header]) if j > item_col and _text(c)]
    if len(value_cols) != n_levels:
        raise ValueError(
            f"Header has {len(value_cols)} level columns after 'Item'; expected {n_levels}"
        )
    heads: list[HeadRow] = []
    section, group = "", ""
    for i, row in enumerate(rows[header + 1 :], start=header + 2):
        row = row + [None] * (max(value_cols) + 1 - len(row))
        lead = " ".join(_text(c) for c in row[: item_col + 1] if _text(c))
        sno = _text(row[sno_col]) if sno_col >= 0 else ""
        item = _text(row[item_col])
        values = [row[j] for j in value_cols]
        m = SECTION_RE.match(lead)
        if m and not any(_text(v) for v in values):
            section, group = m.group(1), m.group(2).strip()
            continue
        if re.fullmatch(r"\d+(\.0)?", sno) and item:
            if not section:
                raise ValueError(f"Row {i}: item before any section row (e.g. 'A. Utility')")
            heads.append(HeadRow(section, group, int(float(sno)), item, values, i))
        elif item and not sno and heads and heads[-1].section == section:
            heads[-1].name = f"{heads[-1].name} {item}"  # wrapped item text on its own row
            heads[-1].raw = [
                v if _text(v) else old for v, old in zip(values, heads[-1].raw, strict=True)
            ]
    if not heads:
        raise ValueError("No expense heads found under the header")
    return heads


def _cells(heads: list[HeadRow], levels: list[ApprovalLevel]) -> list[str]:
    errors = []
    names: dict[str, int] = {}
    for h in heads:
        if len(h.name) > 150:
            errors.append(f"Row {h.line}: name longer than 150 characters")
        key = h.name.lower()
        if key in names:
            errors.append(f"Row {h.line}: '{h.name}' repeats row {names[key]}")
        names[key] = h.line
        try:
            h.cells = [parse_cell(v) for v in h.raw]
            check_order(list(zip(levels, h.cells, strict=True)))
        except ValueError as err:
            errors.append(f"Row {h.line} '{h.name}': {err}")
    return errors


def run(
    db: Session,
    path: Path,
    level_codes: list[str],
    apply: bool,
    deactivate_others: bool,
    actor: User | None,
) -> list[str]:
    """Return a report. Without apply nothing is kept (the transaction is rolled back)."""
    by_code = {lv.code: lv for lv in db.execute(select(ApprovalLevel)).scalars()}
    missing = [c for c in level_codes if c not in by_code or not by_code[c].is_active]
    if missing:
        raise ValueError(f"Unknown or inactive approval level(s): {missing}")
    levels = [by_code[c] for c in level_codes]
    heads = parse(read_rows(path), len(levels))
    errors = _cells(heads, levels)
    if errors:
        raise ValueError("The sheet has problems; nothing was imported:\n  " + "\n  ".join(errors))

    report: list[str] = []
    sections = sorted({h.section for h in heads})
    created = changed = 0
    seen: set[int] = set()
    for h in heads:
        head = (
            db.execute(select(ExpenseType).where(func.lower(ExpenseType.name) == h.name.lower()))
            .scalars()
            .first()
        )
        sort_order = (sections.index(h.section) + 1) * 100 + h.s_no
        if head is None:
            code = f"{h.section}-{h.s_no:02d}"
            if db.execute(select(ExpenseType.id).where(ExpenseType.code == code)).first():
                raise ValueError(f"Row {h.line}: code {code} is already used by another head")
            head = ExpenseType(
                code=code, name=h.name, head_group=h.group, sort_order=sort_order, is_active=True
            )
            db.add(head)
            db.flush()
            created += 1
            audit_service.record(
                db,
                "MASTER_CREATED",
                "expense-types",
                head.id,
                actor=actor,
                details={"code": code, "name": h.name, "head_group": h.group, "source": path.name},
            )
            report.append(f"+ {code:6} {h.name}")
        else:
            before = {"head_group": head.head_group, "sort_order": head.sort_order}
            after = {"head_group": h.group, "sort_order": sort_order}
            if not head.is_active:
                before["is_active"], after["is_active"] = False, True
            if before != after:
                head.head_group, head.sort_order, head.is_active = h.group, sort_order, True
                audit_service.record(
                    db,
                    "MASTER_UPDATED",
                    "expense-types",
                    head.id,
                    actor=actor,
                    details={**audit_service.diff(before, after), "source": path.name},
                )
        seen.add(head.id)
        if set_limits(db, actor, head, list(zip(levels, h.cells, strict=True)), path.name):
            changed += 1
            report.append(
                f"~ {head.code:6} {h.name}: "
                + " / ".join(
                    f"{lv.code} {_label(c)}" for lv, c in zip(levels, h.cells, strict=True)
                )
            )

    deactivated = 0
    if deactivate_others:
        others = db.execute(
            select(ExpenseType).where(ExpenseType.is_active.is_(True), ExpenseType.id.notin_(seen))
        ).scalars()
        for t in others:
            t.is_active = False
            deactivated += 1
            audit_service.record(
                db,
                "MASTER_DEACTIVATED",
                "expense-types",
                t.id,
                actor=actor,
                details={"reason": f"not on the delegation sheet {path.name}"},
            )
            report.append(f"- {t.code:6} {t.name} (deactivated; past claims keep it)")
    audit_service.record(
        db,
        "DELEGATION_MATRIX_IMPORTED",
        "expense-types",
        None,
        actor=actor,
        details={
            "file": path.name,
            "heads": len(heads),
            "created": created,
            "matrix_changed": changed,
            "deactivated": deactivated,
            "levels": level_codes,
        },
    )
    summary = (
        f"{len(heads)} heads on the sheet: {created} new, {changed} with matrix changes, "
        f"{deactivated} other heads deactivated."
    )
    if apply:
        db.commit()
        report.append(summary + " Saved.")
    else:
        db.rollback()
        report.append(summary + " DRY RUN - nothing saved; add --apply to save.")
    return report


def _label(c: Cell) -> str:
    if c.mode == "LIMIT":
        return inr(c.amount)
    return c.basis or c.mode
