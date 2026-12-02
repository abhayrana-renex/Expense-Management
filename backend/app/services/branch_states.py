"""Set each branch's GST state code and city (portal-only branch_profiles) from a sheet.

Columns: BRANCH (FAR branch name, any case), STATE_CODE (2 digits, e.g. 09 = Uttar Pradesh),
CITY. FAR's branch rows are not touched: the state and city live in the portal's profile.
Each change is audited old -> new; dry run unless `apply`. The bill reader uses the state to
narrow a bill to the branches of the state its GSTIN says (bills/branch.py).
"""

import csv
import re
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Branch, BranchProfile, User
from app.services import audit_service
from app.services.bills import gstin as gst


def run(db: Session, path: Path, apply: bool, actor: User | None) -> list[str]:
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    report: list[str] = []
    changed = same = 0
    for row in rows:
        name = (row.get("BRANCH") or "").strip()
        code = (row.get("STATE_CODE") or "").strip().zfill(2) if row.get("STATE_CODE") else ""
        city = (row.get("CITY") or "").strip() or None
        if not name:
            continue
        if code and (not re.fullmatch(r"\d{2}", code) or code not in gst.STATE_CODES):
            report.append(f"  x {name}: '{code}' is not a GST state code")
            continue
        branch = (
            db.execute(select(Branch).where(func.upper(func.btrim(Branch.name)) == name.upper()))
            .scalars()
            .first()
        )
        if branch is None:
            report.append(f"  ? no FAR branch named {name}")
            continue
        profile = db.get(BranchProfile, branch.id) or BranchProfile(branch_id=branch.id)
        before = {"state_code": profile.state_code, "city": profile.city}
        after = {"state_code": code or None, "city": city}
        if before == after:
            same += 1
            continue
        profile.state_code, profile.city = after["state_code"], after["city"]
        db.add(profile)
        db.flush()
        audit_service.record(
            db,
            "MASTER_UPDATED",
            "branches",
            branch.id,
            actor=actor,
            details={
                "profile_only": True,
                "source": path.name,
                **{k: [before[k], after[k]] for k in after if before[k] != after[k]},
            },
        )
        changed += 1
        report.append(
            f"  + {branch.name}: {after['state_code'] or '-'} "
            f"({gst.STATE_CODES.get(after['state_code'] or '', 'no state')})"
            f", {after['city'] or '-'}"
        )
    report.insert(0, f"{changed} branches updated, {same} already right")
    if apply:
        db.commit()
        report.append("APPLIED")
    else:
        db.rollback()
        report.append("DRY RUN (nothing saved; add --apply)")
    return report
