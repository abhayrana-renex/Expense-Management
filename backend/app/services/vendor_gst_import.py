"""Load a vendor's GSTINs (one per state it bills from) from a sheet into the vendor master.

Any .xlsx / .csv / .txt works: every GSTIN-looking value in it is taken, wherever it sits;
blanks, "NA" and repeats are skipped. Each GSTIN is check-digit validated, and one already
registered to another vendor is reported, never moved. Dry run unless `apply`; every
registration and the run itself are audited. A bill showing one of these GSTINs is then
matched to this vendor (or to the vendor's account that the bill's account number names).
"""

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models import Partner, User, VendorGstRegistration
from app.services import audit_service, vendor_master_service
from app.services.bills import gstin as gst
from app.services.delegation_import import read_rows

TOKEN = re.compile(r"[0-9A-Z]{15}")


def read_gstins(path: Path) -> tuple[list[str], list[str]]:
    """(GSTIN-shaped values in file order without repeats, values that look like a GSTIN
    but fail its check digit or state code)."""
    if path.suffix.lower() == ".txt":
        cells = path.read_text(encoding="utf-8-sig").split()
    else:
        cells = [c for row in read_rows(path) for c in row]
    found: list[str] = []
    bad: list[str] = []
    for cell in cells:
        for token in TOKEN.findall(re.sub(r"\s+", "", str(cell or "")).upper()):
            target = found if gst.is_valid(token) else bad
            if token not in target:
                target.append(token)
    return found, bad


def run(db: Session, path: Path, vendor_id: int, apply: bool, actor: User | None) -> list[str]:
    vendor = db.get(Partner, vendor_id)
    if vendor is None:
        raise ValueError(f"No vendor with id {vendor_id}")
    found, bad = read_gstins(path)
    if not found and not bad:
        raise ValueError(f"{path.name}: no GSTIN in the file")
    report = [f"Vendor {vendor.id}: {vendor.name} ({vendor.status})"]
    added: list[str] = []
    for value in found:
        state = gst.state_of(value) or "?"
        existing = db.execute(
            select(VendorGstRegistration).where(VendorGstRegistration.gstin == value)
        ).scalar_one_or_none()
        if existing is not None and existing.partner_id == vendor.id:
            report.append(f"  = {value}  {state}: already on this vendor")
            continue
        if existing is not None:
            other = db.get(Partner, existing.partner_id)
            report.append(
                f"  ! {value}  {state}: registered to {other.name if other else 'another vendor'}"
                " - left there (move it on the vendor screen if that is wrong)"
            )
            continue
        try:
            vendor_master_service.register_gst(
                db, actor, vendor.id, {"gstin": value, "source": f"import {path.name}"}
            )
        except AppError as err:
            report.append(f"  ! {value}  {state}: {err.detail}")
            continue
        added.append(value)
        report.append(f"  + {value}  {state}")
    report += [f"  x {value}: not a valid GSTIN (check digit / state) - skipped" for value in bad]
    if added:
        audit_service.record(
            db,
            "VENDOR_GST_IMPORTED",
            "vendor",
            vendor.id,
            actor=actor,
            details={"file": path.name, "added": added, "invalid": bad},
        )
    summary = f"{len(added)} added, {len(found) - len(added)} unchanged, {len(bad)} invalid"
    if apply:
        db.commit()
        report.append(f"APPLIED: {summary}")
    else:
        db.rollback()
        report.append(f"DRY RUN (nothing saved; add --apply): {summary}")
    return report
