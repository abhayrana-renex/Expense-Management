"""A vendor's state GSTINs in the vendor master, and bills matched by them.

"Skyfone" is made up. Like a real telecom company it has one GSTIN per state and FAR keeps
one vendor per account ("Skyfone-Pune-7012345678"), sometimes with a "-Dup" copy.
"""

from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import AuditLog, Partner, VendorGstRegistration
from app.services import vendor_gst_import
from app.services.bills.vendor_match import match_vendor

HARYANA, DELHI, MAHARASHTRA = "06AAACS1234F1ZW", "07AAACS1234F1ZU", "27AAACS1234F1ZS"
KARNATAKA = "29AAACS1234F1ZO"  # same company (PAN), a state not on the sheet
RAJASTHAN = "08AAACK5678H1Z8"  # the group's other company in Rajasthan (its own PAN)
BAD = "06AAACS1234F1ZX"  # wrong check digit


@pytest.fixture()
def skyfone(db):
    names = [
        "Skyfone",
        "Skyfone-Pune-7012345678",
        "SKYFONE Pune -7012345678-Dup",
        "Skyfone-Ajmer-7098765432",
        "Cloudnet Data Services",
    ]
    out = {}
    for name in names:
        p = Partner(type="Vendor", name=name, status="Active")
        db.add(p)
        out[name] = p
    db.flush()
    return out


def _sheet(tmp_path: Path, rows: list[str], name: str = "skyfone.csv") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


SHEET = [HARYANA, DELHI, "", HARYANA, "NA", "na", MAHARASHTRA, RAJASTHAN, BAD, DELHI]


def _regs(db, vendor):
    return sorted(
        db.execute(
            select(VendorGstRegistration.gstin).where(VendorGstRegistration.partner_id == vendor.id)
        ).scalars()
    )


def test_dry_run_saves_nothing(db, skyfone, tmp_path):
    company = skyfone["Skyfone"]
    report = vendor_gst_import.run(db, _sheet(tmp_path, SHEET), company.id, False, None)
    assert report[-1] == "DRY RUN (nothing saved; add --apply): 4 added, 0 unchanged, 1 invalid"
    assert _regs(db, company) == []


def test_import_adds_each_state_once_and_audits(db, skyfone, tmp_path):
    company = skyfone["Skyfone"]
    report = vendor_gst_import.run(db, _sheet(tmp_path, SHEET), company.id, True, None)
    assert report[-1] == "APPLIED: 4 added, 0 unchanged, 1 invalid"
    assert _regs(db, company) == sorted([HARYANA, DELHI, MAHARASHTRA, RAJASTHAN])
    states = dict(
        db.execute(
            select(VendorGstRegistration.gstin, VendorGstRegistration.state).where(
                VendorGstRegistration.partner_id == company.id
            )
        ).all()
    )
    assert states[HARYANA] == "Haryana" and states[MAHARASHTRA] == "Maharashtra"
    assert any(BAD in line and "not a valid GSTIN" in line for line in report)
    actions = list(
        db.execute(
            select(AuditLog.action, AuditLog.details).where(
                AuditLog.entity_type == "vendor", AuditLog.entity_id == str(company.id)
            )
        ).all()
    )
    assert [a for a, _ in actions].count("VENDOR_GST_ADDED") == 4
    (summary,) = [d for a, d in actions if a == "VENDOR_GST_IMPORTED"]
    assert summary == {
        "file": "skyfone.csv",
        "added": [HARYANA, DELHI, MAHARASHTRA, RAJASTHAN],
        "invalid": [BAD],
    }

    again = vendor_gst_import.run(db, _sheet(tmp_path, SHEET), company.id, True, None)
    assert again[-1] == "APPLIED: 0 added, 4 unchanged, 1 invalid"


def test_gstin_of_another_vendor_is_reported_not_moved(db, skyfone, tmp_path):
    other = skyfone["Cloudnet Data Services"]
    vendor_gst_import.run(db, _sheet(tmp_path, [DELHI]), other.id, True, None)
    report = vendor_gst_import.run(db, _sheet(tmp_path, SHEET), skyfone["Skyfone"].id, True, None)
    assert any(DELHI in line and "registered to Cloudnet Data Services" in line for line in report)
    assert _regs(db, other) == [DELHI]


def test_xlsx_with_gstins_anywhere(db, skyfone, tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["State", "GSTIN"])
    ws.append(["Haryana", f" {HARYANA} "])
    ws.append(["Delhi", DELHI.lower()])
    ws.append([None, "NA"])
    path = tmp_path / "gst.xlsx"
    wb.save(path)
    report = vendor_gst_import.run(db, path, skyfone["Skyfone"].id, True, None)
    assert report[-1] == "APPLIED: 2 added, 0 unchanged, 0 invalid"


def test_empty_sheet_and_unknown_vendor_are_refused(db, skyfone, tmp_path):
    with pytest.raises(ValueError, match="no GSTIN"):
        vendor_gst_import.run(db, _sheet(tmp_path, ["NA", ""]), skyfone["Skyfone"].id, True, None)
    with pytest.raises(ValueError, match="No vendor"):
        vendor_gst_import.run(db, _sheet(tmp_path, [HARYANA]), 99_999_999, True, None)


# ---------- bills matched by the registered GSTINs ----------


@pytest.fixture()
def registered(db, skyfone, tmp_path):
    vendor_gst_import.run(db, _sheet(tmp_path, SHEET), skyfone["Skyfone"].id, True, None)
    return skyfone


def _match(db, gstin, text="Skyfone Limited\nBroadband bill", rel=None):
    return match_vendor(db, "Skyfone Limited", gstin, text=text, relationship_number=rel)


def test_registered_gstin_names_the_company(db, registered):
    m = _match(db, HARYANA)
    assert (m["id"], m["match"], m["confidence"]) == (registered["Skyfone"].id, "gstin", 0.99)


def test_gstin_plus_account_number_names_the_account(db, registered):
    m = _match(db, MAHARASHTRA, "Skyfone Limited\nAccount No. 7012345678\nPune")
    assert m["id"] == registered["Skyfone-Pune-7012345678"].id  # not the "-Dup" copy
    assert m["match"] == "gstin of Skyfone + account number" and m["confidence"] == 0.99
    labelled = _match(db, RAJASTHAN, "Skyfone\nBill", rel="7098765432")
    assert labelled["id"] == registered["Skyfone-Ajmer-7098765432"].id


def test_account_number_of_another_company_is_ignored(db, registered):
    """A number that is not one of this company's accounts leaves the company match."""
    db.add(Partner(type="Vendor", name="Cloudnet-Gurgaon-7012345679", status="Active"))
    db.flush()
    m = _match(db, HARYANA, "Skyfone\nRef 7012345679")
    assert m["id"] == registered["Skyfone"].id


def test_unregistered_state_still_matches_by_pan(db, registered):
    m = _match(db, KARNATAKA)
    assert (m["id"], m["match"], m["confidence"]) == (
        registered["Skyfone"].id,
        "PAN in GSTIN",
        0.93,
    )
    acct = _match(db, KARNATAKA, "Skyfone\nAccount 7098765432")
    assert (acct["id"], acct["confidence"]) == (registered["Skyfone-Ajmer-7098765432"].id, 0.95)


def test_inactive_registration_no_longer_matches(db, registered):
    reg = db.execute(
        select(VendorGstRegistration).where(VendorGstRegistration.gstin == DELHI)
    ).scalar_one()
    reg.is_active = False
    db.flush()
    m = _match(db, DELHI)
    assert m["match"] == "PAN in GSTIN"  # still Skyfone, through its other states' PAN


def test_read_bill_api_prefills_the_account_vendor(api, registered, monkeypatch):
    from app.services.bills import reader

    text = (
        f"Skyfone Limited\nGSTIN: {MAHARASHTRA}\nTAX INVOICE\nAccount No 7012345678\n"
        "Bill To: Demo Housing Finance, Pune\nTaxable value 1,000.00\nTotal 1,180.00"
    )
    monkeypatch.setattr(
        reader,
        "read",
        lambda *a, **k: reader.ReadResult(lines=text.splitlines(), method=["pdf-text"], pages=1),
    )
    r = api.post(
        "user1",
        "/api/bills/read",
        files={"file": ("bill.pdf", b"%PDF-1.4 test", "application/pdf")},
    )
    assert r.status_code == 201, r.text
    vendor = r.json()["extraction"]["fields"]["vendor_id"]
    assert vendor["value"] == registered["Skyfone-Pune-7012345678"].id
    assert vendor["label"] == "Skyfone-Pune-7012345678"
