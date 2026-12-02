"""Load the company's vendor GST list (PARTY_NAME, GST_NO - one row per vendor and state).

* Each party is matched to its FAR vendor by name (letters and digits only), else by a near
  identical spelling (similarity >= 0.95, and only one FAR vendor that close: "ICICl
  Prudential" = "ICICI Prudential"; listed in the report). Any other name is reported,
  never guessed.
* The company's own GSTIN (COMPANY_GSTINS / COMPANY_PANS) is never given to a vendor.
* A GSTIN belongs to one vendor (vendor_gst_registrations.gstin is unique). When several FAR
  vendors share one - the accounts of one company ("Airtel - JAIPUR-7030844108", "Airtel -
  Meerut-...") - the first row keeps it and the rest are reported; a bill still reaches the
  right account through its account number or the PAN (bills/vendor_match.py).
* `release_vendor_id`: a vendor whose earlier registrations this list replaces. Its GSTINs
  that the list gives to another vendor move there; the rest are switched off. Nothing is
  deleted; every change is audited. Dry run unless `apply`.
"""

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import utcnow
from app.models import Partner, User, VendorGstRegistration
from app.services import audit_service, vendor_master_service
from app.services.bills import gstin as gst
from app.services.delegation_import import read_rows


def norm(name: object) -> str:
    """Names compare on letters and digits only: "ART CAPITAL INDIA PVT" == "ARTCAPITALINDIAPVT"
    (sheets and screenshots lose or add spaces and punctuation)."""
    return re.sub(r"[^0-9a-z]", "", str(name or "").casefold())


def _header_key(cell: object) -> str:
    return re.sub(r"\s+", " ", str(cell or "")).strip().casefold()


def _columns(header: list[object]) -> tuple[int, int]:
    cells = [_header_key(c) for c in header]
    name = next((i for i, c in enumerate(cells) if "name" in c or c == "party"), None)
    gcol = next((i for i, c in enumerate(cells) if c in ("gst_no", "gstin", "gst no", "gst")), None)
    if name is None or gcol is None:
        raise ValueError("Need a PARTY_NAME (name) column and a GST_NO (GSTIN) column")
    return name, gcol


@dataclass
class Plan:
    pairs: list[tuple[Partner, str]] = field(default_factory=list)
    unmatched: Counter = field(default_factory=Counter)
    invalid: list[tuple[str, str]] = field(default_factory=list)
    blank: int = 0
    shared: list[tuple[str, str, str]] = field(default_factory=list)  # gstin, kept, skipped
    ours: list[tuple[str, str]] = field(default_factory=list)  # our own GSTIN on a vendor row
    close: dict[str, str] = field(default_factory=dict)  # list name -> FAR name (spelling)


CLOSE = 0.95  # "ICICl Prudential" = "ICICI Prudential"; 0.94 already pairs different parties


def _close(key: str, keys: list[str]) -> str | None:
    """The one FAR name spelt almost like this one, else None (none, or two equally close)."""
    hits = difflib.get_close_matches(key, keys, n=2, cutoff=CLOSE)
    if len(hits) == 2 and difflib.SequenceMatcher(None, key, hits[1]).ratio() >= CLOSE:
        return None
    return hits[0] if hits else None


def plan(db: Session, rows: list[list[object]]) -> Plan:
    head = next(i for i, r in enumerate(rows) if any(norm(c) for c in r))
    name_col, gst_col = _columns(rows[head])
    vendors: dict[str, Partner] = {}
    for p in db.execute(select(Partner).order_by(Partner.id)).unique().scalars():
        key = norm(p.name)
        # Several FAR rows with one name: the active one, else the first.
        if key not in vendors or (not vendors[key].is_active and p.is_active):
            vendors[key] = p
    keys = list(vendors)
    out = Plan()
    owner: dict[str, Partner] = {}
    seen: set[tuple[int, str]] = set()
    for row in rows[head + 1 :]:
        name = str(row[name_col] or "").strip() if name_col < len(row) else ""
        raw = re.sub(r"[^0-9A-Za-z]", "", str(row[gst_col] or "") if gst_col < len(row) else "")
        value = raw.upper()
        if not name and not value:
            continue
        if not value or value in ("NA", "NIL", "NONE"):
            out.blank += 1
            continue
        if not gst.is_valid(value):
            out.invalid.append((name, value))
            continue
        if value in settings.company_gstins or value[2:12] in settings.company_pans:
            # The company's own registration (e.g. on a loan row): bills addressed to us
            # carry it, so it must never point at a vendor.
            out.ours.append((name, value))
            continue
        vendor = vendors.get(norm(name))
        if vendor is None and (near := _close(norm(name), keys)):
            vendor = vendors[near]
            out.close[name] = vendor.name
        if vendor is None:
            out.unmatched[name] += 1
            continue
        if (vendor.id, value) in seen:
            continue
        seen.add((vendor.id, value))
        if value in owner and owner[value].id != vendor.id:
            out.shared.append((value, owner[value].name, vendor.name))
            continue
        owner[value] = vendor
        out.pairs.append((vendor, value))
    return out


def run(
    db: Session,
    path: Path,
    apply: bool,
    actor: User | None,
    release_vendor_id: int | None = None,
) -> list[str]:
    p = plan(db, read_rows(path))
    wanted = {g: v for v, g in p.pairs}
    added = moved = kept = reactivated = conflicts = 0
    report: list[str] = []
    for vendor, value in p.pairs:
        reg = db.execute(
            select(VendorGstRegistration).where(VendorGstRegistration.gstin == value)
        ).scalar_one_or_none()
        if reg is None:
            vendor_master_service.register_gst(
                db, actor, vendor.id, {"gstin": value, "source": f"list {path.name}"}
            )
            added += 1
        elif reg.partner_id == vendor.id:
            if reg.is_active:
                kept += 1
            else:
                reg.is_active, reg.updated_at = True, utcnow()
                audit_service.record(
                    db,
                    "VENDOR_GST_UPDATED",
                    "vendor",
                    vendor.id,
                    actor=actor,
                    details={"gstin": value, "is_active": [False, True]},
                )
                reactivated += 1
        elif release_vendor_id and reg.partner_id == release_vendor_id:
            audit_service.record(
                db,
                "VENDOR_GST_MOVED",
                "vendor",
                vendor.id,
                actor=actor,
                details={
                    "gstin": value,
                    "from_vendor": reg.partner_id,
                    "to_vendor": vendor.id,
                    "source": f"list {path.name}",
                },
            )
            reg.partner_id, reg.is_active, reg.updated_at = vendor.id, True, utcnow()
            moved += 1
        else:
            other = db.get(Partner, reg.partner_id)
            report.append(
                f"  ! {value}: already on {other.name if other else reg.partner_id} "
                f"- left there (list says {vendor.name})"
            )
            conflicts += 1
    released = 0
    db.flush()  # the moves above must be seen by the query below
    if release_vendor_id:
        for reg in db.execute(
            select(VendorGstRegistration).where(
                VendorGstRegistration.partner_id == release_vendor_id,
                VendorGstRegistration.is_active.is_(True),
            )
        ).scalars():
            if wanted.get(reg.gstin) is None or wanted[reg.gstin].id != release_vendor_id:
                reg.is_active, reg.updated_at = False, utcnow()
                audit_service.record(
                    db,
                    "VENDOR_GST_UPDATED",
                    "vendor",
                    release_vendor_id,
                    actor=actor,
                    details={
                        "gstin": reg.gstin,
                        "is_active": [True, False],
                        "source": f"replaced by {path.name}",
                    },
                )
                released += 1
    db.flush()
    vendors = len({v.id for v, _ in p.pairs})
    audit_service.record(
        db,
        "VENDOR_GST_LIST_IMPORTED",
        "vendor",
        None,
        actor=actor,
        details={
            "file": path.name,
            "vendors": vendors,
            "added": added,
            "moved": moved,
            "reactivated": reactivated,
            "switched_off": released,
            "conflicts": conflicts,
            "unmatched_names": len(p.unmatched),
            "invalid": len(p.invalid),
        },
    )
    report = [
        f"{len(p.pairs)} vendor GSTINs for {vendors} vendors: {added} added, {moved} moved, "
        f"{kept} already there, {reactivated} switched back on, {released} switched off "
        f"(replaced), {conflicts} left on another vendor",
        f"Skipped: {p.blank} rows without a GSTIN, {len(p.invalid)} invalid GSTINs, "
        f"{sum(p.unmatched.values())} rows whose name is not a FAR vendor "
        f"({len(p.unmatched)} names), {len(p.shared)} GSTINs shared by two vendors, "
        f"{len(p.ours)} rows with our own GSTIN",
        *report,
        *[f"  x invalid: {n} -> {v}" for n, v in p.invalid],
        *[f"  ? no FAR vendor named: {n}" for n in sorted(p.unmatched)],
        *[f"  = {v} kept on {a}; also listed for {b}" for v, a, b in p.shared],
        *[f"  - our own GSTIN, not given to a vendor: {n} -> {v}" for n, v in p.ours],
        *[f"  ~ matched by close spelling: {a} -> {b}" for a, b in sorted(p.close.items())],
    ]
    if apply:
        db.commit()
        report.append("APPLIED")
    else:
        db.rollback()
        report.append("DRY RUN (nothing saved; add --apply)")
    return report
