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


# ---------- the company's full list (PARTY_NAME, GST_NO) ----------

from app.services import vendor_gst_list  # noqa: E402

CLOUD_DL, CLOUD_MH = "07AAACC4321D1ZC", "27AAACC4321D1ZA"


def _list(tmp_path: Path, rows: list[tuple[str, str]]) -> Path:
    path = tmp_path / "gst_list.csv"
    lines = ["PARTY_NAME,GST_NO", *[f'"{n}",{g}' for n, g in rows]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


LIST = [
    ("  cloudnet   data SERVICES ", CLOUD_DL),  # case and spacing do not matter
    ("Cloudnet Data Services", CLOUD_MH),  # a second state for the same vendor
    ("Cloudnet Data Services", CLOUD_DL),  # repeated row
    ("Skyfone-Pune-7012345678", MAHARASHTRA),
    ("Skyfone-Ajmer-7098765432", MAHARASHTRA),  # same company's GSTIN on another account
    ("Skyfone-Ajmer-7098765432", RAJASTHAN),
    ("Nobody Traders", HARYANA),  # not a FAR vendor
    ("Skyfone", "NA"),
    ("Skyfone", ""),
    ("Skyfone", BAD),
]


def test_list_dry_run_saves_nothing(db, skyfone, tmp_path):
    report = vendor_gst_list.run(db, _list(tmp_path, LIST), False, None)
    assert report[-1] == "DRY RUN (nothing saved; add --apply)"
    assert _regs(db, skyfone["Cloudnet Data Services"]) == []


def test_list_matches_vendors_by_name_and_reports_the_rest(db, skyfone, tmp_path):
    report = vendor_gst_list.run(db, _list(tmp_path, LIST), True, None)
    assert report[0] == (
        "4 vendor GSTINs for 3 vendors: 4 added, 0 moved, 0 already there, "
        "0 switched back on, 0 switched off (replaced), 0 left on another vendor"
    )
    assert report[1] == (
        "Skipped: 2 rows without a GSTIN, 1 invalid GSTINs, 1 rows whose name is not a FAR "
        "vendor (1 names), 1 GSTINs shared by two vendors, 0 rows with our own GSTIN"
    )
    assert _regs(db, skyfone["Cloudnet Data Services"]) == [CLOUD_DL, CLOUD_MH]
    assert _regs(db, skyfone["Skyfone-Pune-7012345678"]) == [MAHARASHTRA]
    assert _regs(db, skyfone["Skyfone-Ajmer-7098765432"]) == [RAJASTHAN]  # Maharashtra: Pune's
    assert "  ? no FAR vendor named: Nobody Traders" in report
    assert f"  x invalid: Skyfone -> {BAD}" in report
    assert (
        f"  = {MAHARASHTRA} kept on Skyfone-Pune-7012345678; also listed for "
        "Skyfone-Ajmer-7098765432"
    ) in report
    again = vendor_gst_list.run(db, _list(tmp_path, LIST), True, None)
    assert again[0].startswith("4 vendor GSTINs for 3 vendors: 0 added, 0 moved, 4 already there")


def test_list_replaces_an_earlier_load(db, skyfone, tmp_path):
    """The first load put every GSTIN on the company record; the full list says who owns
    each: listed ones move to their vendor, the rest are switched off (never deleted)."""
    company = skyfone["Skyfone"]
    vendor_gst_import.run(
        db, _sheet(tmp_path, [HARYANA, DELHI, MAHARASHTRA]), company.id, True, None
    )
    rows = [("Skyfone-Pune-7012345678", MAHARASHTRA), ("Cloudnet Data Services", CLOUD_DL)]
    report = vendor_gst_list.run(
        db, _list(tmp_path, rows), True, None, release_vendor_id=company.id
    )
    assert report[0].startswith("2 vendor GSTINs for 2 vendors: 1 added, 1 moved")
    assert "2 switched off (replaced)" in report[0]
    assert _regs(db, skyfone["Skyfone-Pune-7012345678"]) == [MAHARASHTRA]
    active = sorted(
        db.execute(
            select(VendorGstRegistration.gstin, VendorGstRegistration.is_active).where(
                VendorGstRegistration.partner_id == company.id
            )
        ).all()
    )
    assert active == [(HARYANA, False), (DELHI, False)]  # sorted: 06..., 07...
    moves = db.execute(
        select(AuditLog.details).where(AuditLog.action == "VENDOR_GST_MOVED")
    ).scalars()
    assert [d["gstin"] for d in moves] == [MAHARASHTRA]
    m = match_vendor(db, "Skyfone Limited", MAHARASHTRA, text="Skyfone bill")
    assert m["id"] == skyfone["Skyfone-Pune-7012345678"].id


def test_list_never_takes_a_gstin_from_another_vendor(db, skyfone, tmp_path):
    vendor_gst_list.run(db, _list(tmp_path, [("Cloudnet Data Services", CLOUD_DL)]), True, None)
    report = vendor_gst_list.run(db, _list(tmp_path, [("Skyfone", CLOUD_DL)]), True, None)
    assert (
        f"  ! {CLOUD_DL}: already on Cloudnet Data Services - left there (list says Skyfone)"
        in report
    )
    assert _regs(db, skyfone["Skyfone"]) == []


def test_list_needs_name_and_gst_columns(db, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("Vendor code,Amount\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="PARTY_NAME"):
        vendor_gst_list.run(db, path, True, None)


def test_list_never_gives_our_own_gstin_to_a_vendor(db, skyfone, tmp_path, monkeypatch):
    """A loan row in the sheet carries the company's own GSTIN: bills addressed to us show
    it, so it must never point at a vendor."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "COMPANY_PANS", "AAACC4321D")
    report = vendor_gst_list.run(
        db, _list(tmp_path, [("Cloudnet Data Services", CLOUD_DL)]), True, None
    )
    assert (
        f"  - our own GSTIN, not given to a vendor: Cloudnet Data Services -> {CLOUD_DL}" in report
    )
    assert _regs(db, skyfone["Cloudnet Data Services"]) == []


def test_list_names_match_without_spaces_or_punctuation(db, skyfone, tmp_path):
    rows = [("CLOUDNETDATA-SERVICES.", CLOUD_DL), ("skyfone pune 7012345678", MAHARASHTRA)]
    vendor_gst_list.run(db, _list(tmp_path, rows), True, None)
    assert _regs(db, skyfone["Cloudnet Data Services"]) == [CLOUD_DL]
    assert _regs(db, skyfone["Skyfone-Pune-7012345678"]) == [MAHARASHTRA]


def test_list_matches_a_near_identical_spelling_only_when_unambiguous(db, skyfone, tmp_path):
    db.add(Partner(type="Vendor", name="Cloudnet Data Service", status="Active"))
    db.add(Partner(type="Vendor", name="Brightway Stationers", status="Active"))
    db.flush()
    rows = [("Brightway Stationerss", CLOUD_DL), ("Cloudnet Data Servicess", CLOUD_MH)]
    report = vendor_gst_list.run(db, _list(tmp_path, rows), True, None)
    brightway = db.execute(
        select(Partner).where(Partner.name == "Brightway Stationers")
    ).scalar_one()
    assert _regs(db, brightway) == [CLOUD_DL]
    assert (
        "  ~ same vendor, written differently: Brightway Stationerss -> Brightway Stationers"
        in report
    )
    # Two FAR vendors are that close ("...Service" / "...Services"): not guessed.
    assert "  ? no FAR vendor named: Cloudnet Data Servicess" in report


def test_pan_never_prefills_another_states_account(db, registered, tmp_path):
    """Only an account vendor holds the company's PAN: a bill from a state with no
    registration is not pre-filled as that account (the accounts are offered instead)."""
    company = registered["Skyfone"]
    for reg in db.execute(
        select(VendorGstRegistration).where(VendorGstRegistration.partner_id == company.id)
    ).scalars():
        reg.is_active = False
    vendor_gst_import.run(
        db, _sheet(tmp_path, [MAHARASHTRA]), registered["Skyfone-Pune-7012345678"].id, True, None
    )
    m = _match(db, KARNATAKA, "Skyfone Limited\nBroadband bill")
    assert (m["id"], m["match"]) == (company.id, "name")  # the company, by its name
    assert registered["Skyfone-Pune-7012345678"].id in [s["id"] for s in m["suggestions"]]
    acct = _match(db, KARNATAKA, "Skyfone Limited\nAccount 7098765432")
    assert acct["id"] == registered["Skyfone-Ajmer-7098765432"].id  # the number still decides


@pytest.mark.parametrize(
    ("listed", "far"),
    [
        ("ZENTRADATASERVICESPRIVATELIMITED", "Zentra Data Services Pvt Ltd"),
        ("Bluefin Connect Solutions Private Limited", "Bluefin connect solution pvt ltd"),
        ("Tarang Radio House (Admin)", "Tarang Radio House"),
        ("QRX Infosolutions-IT", "QRX Infosolutions"),
        ("Snackbay Vending India Pvt. Ltd-Petty Cash", "Snackbay Vending India Pvt.  Ltd"),
        ("Ferox Clentech (P) Ltd", "Ferox Cleantech Pvt Ltd"),
        ("M/S TRUEMARK BIOMETRICINDIA PRIVATE LIMITED", "Truemark Biometric India Pvt Ltd"),
    ],
)
def test_list_finds_the_same_vendor_written_differently(db, tmp_path, listed, far):
    vendor = Partner(type="Vendor", name=far, status="Active")
    db.add(vendor)
    db.flush()
    vendor_gst_list.run(db, _list(tmp_path, [(listed, CLOUD_DL)]), True, None)
    assert _regs(db, vendor) == [CLOUD_DL]


@pytest.mark.parametrize(
    ("listed", "far"),
    [
        ("Keshavam Enterprises", "Keshav Enterprises"),  # another party
        ("Brainline Consultants Ltd.-Delhi", "Brainline Consultants Ltd.(UP)"),  # another state
        ("DEMOPERSON-DSA-426", "Demo Person-1755-E"),  # another person / number
        ("Ganesha Traders", "Shri Ganesha Traders"),
    ],
)
def test_list_never_joins_different_vendors(db, tmp_path, listed, far):
    vendor = Partner(type="Vendor", name=far, status="Active")
    db.add(vendor)
    db.flush()
    report = vendor_gst_list.run(db, _list(tmp_path, [(listed, CLOUD_DL)]), True, None)
    assert _regs(db, vendor) == []
    assert f"  ? no FAR vendor named: {listed}" in report


def test_canonical_name_is_ambiguous_when_far_has_both(db, tmp_path):
    a = Partner(type="Vendor", name="Pixel Computers", status="Active")
    b = Partner(type="Vendor", name="Pixel Computers-IT", status="Active")
    db.add_all([a, b])
    db.flush()
    vendor_gst_list.run(db, _list(tmp_path, [("Pixel Computers (Admin)", CLOUD_DL)]), True, None)
    assert _regs(db, a) == [] and _regs(db, b) == []


def test_list_creates_missing_vendors_with_their_gstins(db, skyfone, tmp_path):
    rows = [
        ("Nova Office Supplies", CLOUD_DL),
        ("nova office supplies", CLOUD_MH),
        ("Cloudnet Data Services", HARYANA),
        ("Second Nova", CLOUD_DL),
    ]
    report = vendor_gst_list.run(db, _list(tmp_path, rows), True, None, create_missing=True)
    nova = db.execute(select(Partner).where(Partner.name == "Nova Office Supplies")).scalar_one()
    assert (nova.type, nova.status) == ("Vendor", "Active")  # the FAR way
    assert _regs(db, nova) == [CLOUD_DL, CLOUD_MH]  # one vendor for both spellings
    assert _regs(db, skyfone["Cloudnet Data Services"]) == [HARYANA]
    second = db.execute(select(Partner).where(Partner.name == "Second Nova")).scalar_one()
    assert _regs(db, second) == []  # its GSTIN is Nova's: reported, not taken
    assert f"  = {CLOUD_DL} kept on Nova Office Supplies; also listed for Second Nova" in report
    assert "  + new FAR vendor: Nova Office Supplies" in report
    created = db.execute(
        select(AuditLog).where(
            AuditLog.action == "MASTER_CREATED", AuditLog.entity_id == str(nova.id)
        )
    ).scalar_one()
    assert created.details["shared_with_far"] is True
    # Running it again creates nothing new.
    again = vendor_gst_list.run(db, _list(tmp_path, rows), True, None, create_missing=True)
    assert again[0] == "0 new FAR vendors created from the list, 0 not created"


def test_list_create_missing_dry_run_creates_nothing(db, tmp_path):
    rows = [("Nova Office Supplies", CLOUD_DL), ("Second Nova", CLOUD_MH)]
    dry = vendor_gst_list.run(db, _list(tmp_path, rows), False, None, create_missing=True)
    assert dry[0] == "2 new FAR vendors created from the list, 0 not created"
    assert dry[-1] == "DRY RUN (nothing saved; add --apply)"
    assert db.execute(select(Partner).where(Partner.name == "Nova Office Supplies")).first() is None


# ---------- assurance at expense time: bill GSTIN vs the vendor master ----------


def _check(api, gstin, vendor_id=None, user="user1"):
    params = {"gstin": gstin, **({"vendor_id": vendor_id} if vendor_id else {})}
    r = api.get(user, "/api/bills/gstin-check", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_gstin_check_answers_every_case(api, registered):
    pune = registered["Skyfone-Pune-7012345678"].id
    company = registered["Skyfone"].id
    ok = _check(api, HARYANA, company)
    assert (ok["status"], ok["message"]) == ("match", "GSTIN matches the vendor master")
    assert ok["vendor_gstins"] == sorted([HARYANA, DELHI, MAHARASHTRA, RAJASTHAN])
    other = _check(api, HARYANA, pune)  # Skyfone's GSTIN, but the Pune account was chosen
    assert (other["status"], other["owner_id"]) == ("other_vendor", company)
    assert other["message"] == "GSTIN is registered to Skyfone, not this vendor"
    unknown = _check(api, KARNATAKA, company)
    assert (unknown["status"], unknown["message"]) == (
        "not_in_master",
        "GSTIN is not in the vendor master for Skyfone",
    )
    whose = _check(api, DELHI)  # no vendor chosen yet
    assert (whose["status"], whose["owner_name"]) == ("registered_to", "Skyfone")
    assert _check(api, BAD, company)["status"] == "invalid"
    assert _check(api, "", company)["status"] == "no_gstin"
    # Approvers (who read expenses) may ask too; nobody unauthenticated.
    assert _check(api, HARYANA, company, user="approver1")["status"] == "match"
    assert api.c.get("/api/bills/gstin-check", params={"gstin": HARYANA}).status_code == 401


def test_submit_warns_when_the_bill_gstin_is_not_the_vendors(api, registered):
    company = registered["Skyfone"].id
    head = api.lookup("user1", "expense-types", "OFFICE")

    def claim(gstin):
        body = {
            "expense_type_id": head,
            "items": [
                {
                    "expense_date": "2026-10-01",
                    "description": "Bill",
                    "taxable_amount": "100.00",
                    "bill_number": f"G-{gstin[-4:]}-{len(gstin)}",
                    "vendor_id": company,
                    "supplier_gstin": gstin,
                }
            ],
        }
        r = api.post("user1", "/api/expenses", json=body)
        assert r.status_code == 201, r.text
        return api.post("user1", f"/api/expenses/{r.json()['id']}/validate").json()["issues"]

    def gst_issues(issues):
        return [
            (i["code"], i["severity"], i["message"])
            for i in issues
            if i["code"] == "GSTIN_NOT_IN_VENDOR_MASTER"
        ]

    assert gst_issues(claim(HARYANA)) == []  # the vendor's own GSTIN: nothing to say
    assert gst_issues(claim(KARNATAKA)) == [
        (
            "GSTIN_NOT_IN_VENDOR_MASTER",
            "WARN",
            f"Line 1: GSTIN is not in the vendor master for Skyfone ({KARNATAKA})",
        )
    ]
