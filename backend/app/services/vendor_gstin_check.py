"""Is the GSTIN on a bill one of the chosen vendor's GSTINs in the vendor master?

Used live by the expense form (GET /bills/gstin-check) and again at submit
(expense_rules.validate_for_submit), so the answer the person saw is the answer the
approvers see. A vendor's GSTINs are its own GSTIN (vendor profile) plus its active GST
registrations (one per state, vendor_gst_registrations).
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Partner, VendorGstRegistration, VendorProfile
from app.services.bills import gstin as gst
from app.services.bills.vendor_match import _by_gstin

# match          the GSTIN is one of the chosen vendor's
# other_vendor   the GSTIN belongs to another vendor in the master
# not_in_master  no vendor in the master has this GSTIN
# registered_to  no vendor chosen yet; the master knows whose GSTIN it is
# invalid        not a valid GSTIN (check digit / state)
# no_gstin       nothing to check


@dataclass
class GstinCheck:
    status: str
    message: str
    gstin: str | None = None
    owner_id: int | None = None
    owner_name: str | None = None
    vendor_gstins: list[str] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "match"


def gstins_of(db: Session, partner_id: int) -> list[str]:
    own = db.execute(
        select(VendorProfile.gstin).where(VendorProfile.partner_id == partner_id)
    ).scalar_one_or_none()
    regs = db.execute(
        select(VendorGstRegistration.gstin)
        .where(
            VendorGstRegistration.partner_id == partner_id,
            VendorGstRegistration.is_active.is_(True),
        )
        .order_by(VendorGstRegistration.gstin)
    ).scalars()
    return list(dict.fromkeys([g for g in [own, *regs] if g]))


def check(db: Session, gstin: str | None, vendor_id: int | None) -> GstinCheck:
    value = (gstin or "").strip().upper()
    if not value:
        return GstinCheck("no_gstin", "")
    if not gst.is_valid(value):
        return GstinCheck("invalid", "Not a valid GSTIN", value)
    owner = _by_gstin(db, value)
    who = {"owner_id": owner.id, "owner_name": owner.name} if owner else {}
    if vendor_id:
        vendor = db.get(Partner, vendor_id)
        mine = gstins_of(db, vendor_id)
        if value in mine:
            return GstinCheck(
                "match", "GSTIN matches the vendor master", value, vendor_gstins=mine, **who
            )
        if owner is not None:
            return GstinCheck(
                "other_vendor",
                f"GSTIN is registered to {owner.name}, not this vendor",
                value,
                vendor_gstins=mine,
                **who,
            )
        name = vendor.name if vendor else "this vendor"
        return GstinCheck(
            "not_in_master",
            f"GSTIN is not in the vendor master for {name}",
            value,
            vendor_gstins=mine,
        )
    if owner is not None:
        return GstinCheck("registered_to", f"GSTIN is registered to {owner.name}", value, **who)
    return GstinCheck("not_in_master", "GSTIN is not in the vendor master", value)
