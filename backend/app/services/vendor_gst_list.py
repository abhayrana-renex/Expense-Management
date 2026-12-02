"""Load the company's vendor GST list (PARTY_NAME, GST_NO - one row per vendor and state).

* Each party is matched to its FAR vendor by name (letters and digits only), else as the same
  vendor written differently (see `canon`: legal form, department tags, "M/S"), else by a
  near identical spelling (similarity >= 0.95) - always only when exactly one FAR vendor
  fits, and listed in the report. Any other name is reported, never guessed.
* The company's own GSTIN (COMPANY_GSTINS / COMPANY_PANS) is never given to a vendor.
* A GSTIN belongs to one vendor (vendor_gst_registrations.gstin is unique). When several FAR
  vendors share one - the accounts of one company ("Telco - Jaipur-70xxxxxxxx", "Telco -
  Meerut-70xxxxxxxx") - the first row keeps it and the rest are reported; a bill still
  reaches the right account through its account number or the PAN (bills/vendor_match.py).
* `release_vendor_id`: a vendor whose earlier registrations this list replaces. Its GSTINs
  that the list gives to another vendor move there; the rest are switched off. Nothing is
  deleted; every change is audited. Dry run unless `apply`.
"""

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import AppError
from app.core.security import utcnow
from app.models import Partner, User, VendorGstRegistration
from app.services import audit_service, master_service, vendor_master_service
from app.services.bills import gstin as gst
from app.services.delegation_import import read_rows


def norm(name: object) -> str:
    """Names compare on letters and digits only: "ART CAPITAL INDIA PVT" == "ARTCAPITALINDIAPVT"
    (sheets and screenshots lose or add spaces and punctuation)."""
    return re.sub(r"[^0-9a-z]", "", str(name or "").casefold())


# Department / purpose tags a ledger adds after the vendor's name ("-IT", "(Admin)").
# State tags ("-GUJ", "(UP)") are kept: FAR keeps a vendor per state for some companies.
_TAG = re.compile(
    r"(?:\s*[-(/]\s*(?:it|admin|tech|technical|petty\s*cash|mkt|marketing|amazon|cr\.?)"
    r"\s*\)?\s*\.?)+$",
    re.I,
)
_FORMS = (
    "privatelimited",
    "privateltd",
    "pvtlimited",
    "pvtltd",
    "limited",
    "limites",
    "limted",
    "limite",
    "ltd",
    "llp",
    "pvt",
    "private",
    "inc",
)


def canon(name: object) -> str:
    """The vendor itself, without how a ledger writes it: legal form ("Private Limited" =
    "Pvt Ltd" = "(P) Ltd"), department tags ("-IT", "(Admin)", "-Petty Cash") and "M/S".
    "ZENTRADATASERVICESPRIVATELIMITED" == "Zentra Data Services Pvt Ltd" == "zentradataservices"."""
    s = _TAG.sub("", str(name or ""))
    s = re.sub(r"^\s*m\s*/\s*s\.?\s+", "", s, flags=re.I)
    s = re.sub(r"\(\s*p\s*\)", " pvt ", s, flags=re.I)
    s = norm(s)
    trimmed = True
    while trimmed:
        trimmed = False
        for form in _FORMS:
            if s.endswith(form) and len(s) - len(form) >= 4:
                s, trimmed = s[: -len(form)], True
                break
    return s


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
    # Names with no FAR vendor -> their GSTINs (first spelling of each name, file order).
    missing: dict[str, list[str]] = field(default_factory=dict)
    not_created: list[tuple[str, str]] = field(default_factory=list)  # name, why


CLOSE = 0.95  # "ACMEl Traders" = "ACMEI Traders"; 0.94 already pairs different parties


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
    # The same vendor written another way: only when exactly one FAR vendor fits.
    by_canon: dict[str, set[str]] = {}
    for key, p in vendors.items():
        by_canon.setdefault(canon(p.name), set()).add(key)
    canon_keys = [c for c, ks in by_canon.items() if len(ks) == 1]

    def same_vendor(name: str) -> Partner | None:
        c = canon(name)
        if len(by_canon.get(c, ())) == 1:
            return vendors[next(iter(by_canon[c]))]
        if near := _close(norm(name), keys):
            return vendors[near]
        if c and (near := _close(c, canon_keys)):
            return vendors[next(iter(by_canon[near]))]
        return None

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
        if vendor is None and (vendor := same_vendor(name)) is not None:
            out.close[name] = vendor.name
        if vendor is None:
            out.unmatched[name] += 1
            spelt = next((n for n in out.missing if norm(n) == norm(name)), name)
            gstins = out.missing.setdefault(spelt, [])
            if value not in gstins:
                gstins.append(value)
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


def _create_missing(db: Session, p: Plan, actor: User | None, source: str) -> list[str]:
    """Each listed party that is not a FAR vendor becomes one (the FAR way: Active, case-
    insensitive duplicate check, audited) and gets its GSTINs. Returns the names created."""
    from app.schemas.masters import VendorIn

    spec = master_service.MASTERS["vendors"]
    taken = {g for _, g in p.pairs}
    created: list[str] = []
    for name, gstins in p.missing.items():
        try:
            with db.begin_nested():  # one refused name never spoils the rest
                vendor = master_service.insert(db, actor, spec, VendorIn(name=name[:200]))
        except AppError as err:  # e.g. created meanwhile under the same name
            p.not_created.append((name, err.detail))
            continue
        except ValidationError:  # e.g. a row with a GSTIN but no name
            p.not_created.append((name or "(no name)", f"not a usable vendor name: {gstins}"))
            continue
        created.append(name)
        for value in gstins:
            if value in taken:
                kept = next(v.name for v, g in p.pairs if g == value)
                p.shared.append((value, kept, name))
                continue
            taken.add(value)
            p.pairs.append((vendor, value))
    done = {norm(n) for n in created}
    p.unmatched = Counter({n: c for n, c in p.unmatched.items() if norm(n) not in done})
    audit_service.record(
        db,
        "VENDORS_CREATED_FROM_LIST",
        "vendor",
        None,
        actor=actor,
        details={"file": source, "created": len(created)},
    )
    return created


def run(
    db: Session,
    path: Path,
    apply: bool,
    actor: User | None,
    release_vendor_id: int | None = None,
    create_missing: bool = False,
) -> list[str]:
    p = plan(db, read_rows(path))
    created = _create_missing(db, p, actor, path.name) if create_missing else []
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
        *[f"  ~ same vendor, written differently: {a} -> {b}" for a, b in sorted(p.close.items())],
        *[f"  + new FAR vendor: {n}" for n in created],
        *[f"  ! not created: {n} ({why})" for n, why in p.not_created],
    ]
    if create_missing:
        report.insert(
            0,
            f"{len(created)} new FAR vendors created from the list, "
            f"{len(p.not_created)} not created",
        )
    if apply:
        db.commit()
        report.append("APPLIED")
    else:
        db.rollback()
        report.append("DRY RUN (nothing saved; add --apply)")
    return report
