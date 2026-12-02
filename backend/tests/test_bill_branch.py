"""Branch from the address on a bill (bills/branch.py), else the Head Office.

The bills below are made up but laid out like real ones: seller letterhead at the top, then
"Bill to" / "Consumer" blocks with our address. Our GSTIN here is a test value.
"""

import pytest

from app.core.config import settings
from app.models import Branch
from app.services.bills import branch

OURS = "08AAACD1234A1ZH"


@pytest.fixture()
def branches(db, monkeypatch):
    """The FAR replica's branches plus the awkward real-world shapes of branch names."""
    monkeypatch.setattr(settings, "BILL_FALLBACK_BRANCH", "head office")
    monkeypatch.setattr(settings, "COMPANY_GSTINS", OURS)
    names = [
        "HEAD OFFICE",
        "MUMBAI",
        "LOWER PAREL",
        "JAIPUR",
        "JAIPUR2",
        "JAIPUR3",
        "DELHI - VASANT KUNJ",
        "DELHI NSP (NORTH + WEST)",
        "PALI",
        "KOTA",
        "GURGAON",
    ]
    out = {}
    for i, name in enumerate(names):
        row = Branch(name=name, code=900 + i, status="Active")
        db.add(row)
        out[name] = row
    gone = Branch(name="UDAIPUR", code=990, status="Inactive")
    db.add(gone)
    out["UDAIPUR"] = gone
    db.flush()
    return out


def _guess(db, text, buyer_gstin=None):
    return branch.guess(db, text, buyer_gstin)


def _bill(seller_block: str, buyer_block: str, body: str = "Service charges 1,000.00") -> str:
    return f"{seller_block}\nTAX INVOICE\n{buyer_block}\n{body}\nTotal 1,180.00"


SELLER_MUMBAI = (
    "Netcore Broadband Pvt Ltd\nPlot 7, Andheri East, Mumbai 400069\nGSTIN: 27AABCN1234C1Z5"
)


def test_billing_address_names_the_branch(db, branches):
    text = _bill(
        SELLER_MUMBAI,
        f"Bill To:\nDemo Housing Finance\nNear Bus Stand, Kota 324001\n" f"GSTIN: {OURS}",
    )
    g = _guess(db, text, OURS)
    assert (g.branch_id, g.name, g.source) == (
        branches["KOTA"].id,
        "KOTA",
        "billing address on the bill",
    )
    assert g.confidence == 0.85


def test_the_sellers_own_city_never_picks_the_branch(db, branches):
    """Vendor in Mumbai, nothing about us: Head Office, not MUMBAI."""
    text = _bill(SELLER_MUMBAI, "Bill To:\nDemo Housing Finance\nCorporate account")
    g = _guess(db, text)
    assert (g.branch_id, g.source) == (branches["HEAD OFFICE"].id, "no branch named on the bill")


def test_most_specific_name_wins(db, branches):
    text = _bill(
        SELLER_MUMBAI,
        "Ship to: Demo Housing Finance, 3rd Floor, Peninsula Park,\n" "Lower Parel, Mumbai 400013",
    )
    assert _guess(db, text).name == "LOWER PAREL"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("Tonk Road, Jaipur 302015", "JAIPUR"),  # not JAIPUR2
        ("Branch: Jaipur 2, Malviya Nagar", "JAIPUR2"),
        ("C-6 Vasant Kunj, New Delhi 110070", "DELHI - VASANT KUNJ"),  # part after the dash
        ("Netaji Subhash Place, Delhi NSP", "DELHI NSP (NORTH + WEST)"),  # (bracket) dropped
        ("Sector 44, Gurgaon, Haryana", "GURGAON"),
        ("GURGAON-122003", "GURGAON"),  # punctuation is not a word
        ("Plot 12, Cyber City, Gurugram, Haryana", "GURGAON"),  # the city's new name
        ("Andheri East, Bombay 400069", "MUMBAI"),  # and its old one
        ("SHOPNO4MAINMARKET TONKROADJAIPUR,302015", "JAIPUR"),  # OCR ran words together
    ],
)
def test_name_shapes(db, branches, address, expected):
    text = _bill(SELLER_MUMBAI, f"Billed to: Demo Housing Finance\n{address}")
    assert _guess(db, text).name == expected


@pytest.mark.parametrize(
    "address",
    [
        "Nagar Palika Road, Sector 5",  # "PALI" inside a word is not Pali
        "Kotak Mahindra Bank building",  # nor is "KOTA" inside Kotak
        "Lake Palace Road, Udaipur",  # Udaipur's branch is closed (Inactive)
        "Head Office, Corporate Tower",  # the fallback is what "no match" means anyway
        "Pin 302001",  # a number is not a branch
        "Defence Colony, New Delhi",  # "DELHI - VASANT KUNJ" needs Vasant Kunj, not just Delhi
        "SURATGARHROAD",  # glued text only finds names of 6+ letters (not SURAT, KOTA)
    ],
)
def test_no_false_matches(db, branches, address):
    text = _bill(SELLER_MUMBAI, f"Bill To: Demo Housing Finance\n{address}")
    g = _guess(db, text)
    assert (g.name, g.source) == ("HEAD OFFICE", "no branch named on the bill")


def test_consumer_address_on_a_utility_bill(db, branches):
    text = (
        "Jaipur Vidyut Vitran Nigam Ltd\nJaipur\n\nELECTRICITY BILL\n"
        "Consumer Name: DEMO HOUSING FINANCE\nConsumer Address: Station Road, Pali 306401\n"
        "Units 412  Amount 3,560.00"
    )
    g = _guess(db, text)
    assert (g.name, g.source) == ("PALI", "billing address on the bill")  # not the seller's Jaipur


def test_our_gstin_marks_the_buyer_block_without_a_label(db, branches):
    text = _bill(SELLER_MUMBAI, f"Demo Housing Finance\nGSTIN {OURS}\nShop 12, Kota")
    assert _guess(db, text, OURS).name == "KOTA"


def test_unlabelled_address_lower_in_the_bill_is_a_weaker_guess(db, branches):
    text = (
        "Quick Print Studio\nGSTIN: 08AABCQ1234C1Z5\nJaipur\n\nInvoice 77\n"
        "Delivered at our Kota office\nPrinting 500.00"
    )
    g = _guess(db, text)
    assert (g.name, g.confidence) == ("KOTA", 0.5)
    assert "check" in g.source


def test_customer_in_the_fine_print_is_not_a_billing_address(db, branches):
    """Telecom bills print the seller's offices after 'customer' in prose."""
    text = (
        "Broadband bill\nDEMO HOUSING FINANCE LIMITED\nShop 4 Main Market\nKota 324005\n"
        "Ship To State Code : 08\nCharges 999.00\n"
        "The router is the provider's property & may be reclaimed if the customer\n"
        "Corporate Identity Number : L748 Provider Ltd, Cyber City, Gurgaon - 122015\n"
    )
    assert _guess(db, text).name == "KOTA"


def test_glued_words_are_a_weaker_guess(db, branches):
    text = _bill(SELLER_MUMBAI, "Bill To: DEMOHOUSINGFINANCEPVTLTD\nTONKROADJAIPUR,302015")
    g = _guess(db, text)
    assert (g.name, g.confidence) == ("JAIPUR", 0.7)
    assert "run together" in g.source


def test_sellers_footer_never_picks_the_branch(db, branches):
    """Jurisdiction, the seller's bank branch and its CIN / PAN address are the seller's."""
    text = (
        "Netcore Broadband Pvt Ltd\nGSTIN: 27AABCN1234C1Z5\nInvoice 9\n\n"
        "Bill To: Demo Housing Finance\nCorporate account\n"
        "Internet 1,000.00\nTotal 1,180.00\n"
        "Subject to Mumbai jurisdiction\nBank: HDFC Bank, Branch & IFSC: Lower Parel\n"
        "CIN U72900MH2022 PAN AABCN1234C\nAddress: Powai,\nMumbai 400076\n"
    )
    assert _guess(db, text).name == "HEAD OFFICE"


def test_no_fallback_configured_means_no_guess(db, branches, monkeypatch):
    monkeypatch.setattr(settings, "BILL_FALLBACK_BRANCH", "")
    assert _guess(db, _bill(SELLER_MUMBAI, "Bill To: Demo Housing Finance")) is None
    monkeypatch.setattr(settings, "BILL_FALLBACK_BRANCH", "NO SUCH BRANCH")
    assert _guess(db, _bill(SELLER_MUMBAI, "Bill To: Demo Housing Finance")) is None


def test_empty_or_unreadable_bill_falls_back(db, branches):
    assert _guess(db, "").name == "HEAD OFFICE"
    assert _guess(db, "\n\n   \n").name == "HEAD OFFICE"


def test_read_bill_api_returns_the_branch(api, branches, monkeypatch):
    """End to end through /api/bills/read, as the form receives it."""
    from app.services.bills import reader

    text = _bill(SELLER_MUMBAI, "Bill To:\nDemo Housing Finance\nNear Bus Stand, Kota 324001")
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
    field = r.json()["extraction"]["fields"]["branch_id"]
    assert field == {
        "value": branches["KOTA"].id,
        "confidence": 0.85,
        "source": "billing address on the bill",
        "label": "KOTA",
    }


# ---------- the GST state on the bill narrows the branches ----------

UP, CG = "09AAACD1234A1ZF", "22AAACD1234A1ZR"  # our registrations in UP and Chhattisgarh


@pytest.fixture()
def states(db, branches):
    """FAR replica + test branches with their GST states (branch_profiles)."""
    from app.models import BranchProfile

    extra = {}
    for i, name in enumerate(["LUCKNOW", "AGRA", "RAIPUR"]):
        b = Branch(name=name, code=950 + i, status="Active")
        db.add(b)
        db.flush()
        extra[name] = b
    for name, code in [("JAIPUR", "08"), ("KOTA", "08"), ("GURGAON", "06"), ("MUMBAI", "27")]:
        db.add(BranchProfile(branch_id=branches[name].id, state_code=code))
    for name, code in [("LUCKNOW", "09"), ("AGRA", "09"), ("RAIPUR", "22")]:
        db.add(BranchProfile(branch_id=extra[name].id, state_code=code))
    db.flush()
    return {**branches, **extra}


def test_named_branch_in_the_bills_gst_state(db, states):
    text = _bill(
        "Awadh Stationers\nGSTIN: 09AABCA1111A1Z0\nHazratganj, Lucknow",
        f"Bill To: Demo Housing Finance\nGomti Nagar, Lucknow 226010\nGSTIN: {UP}",
    )
    g = _guess(db, text, UP)
    assert (g.branch_id, g.confidence) == (states["LUCKNOW"].id, 0.95)
    assert g.source == "billing address + GST state 09 (Uttar Pradesh)"


def test_a_city_in_another_state_never_wins(db, states):
    """A Jaipur vendor billing our UP office: the seller's Jaipur is not our branch."""
    text = _bill(
        "Pink City Traders, MI Road, Jaipur\nGSTIN: 08AABCP2222B1Z0",
        f"Bill To: Demo Housing Finance\nSanjay Place, Agra\nGSTIN: {UP}",
        "Delivered from our Jaipur warehouse",
    )
    g = _guess(db, text, UP)
    assert g.name == "AGRA"


def test_state_with_branches_but_none_named_goes_to_head_office(db, states):
    text = _bill(
        SELLER_MUMBAI, f"Bill To: Demo Housing Finance\nGSTIN: {UP}", "Jaipur office supplies"
    )  # Jaipur is in Rajasthan, not UP
    g = _guess(db, text, UP)
    assert (g.name, g.source) == (
        "HEAD OFFICE",
        "GST state 09 (Uttar Pradesh): 2 branches there, none named on the bill",
    )


def test_the_only_branch_in_the_state(db, states):
    text = _bill(SELLER_MUMBAI, f"Bill To: Demo Housing Finance\nGSTIN: {CG}")
    g = _guess(db, text, CG)
    assert (g.name, g.confidence) == ("RAIPUR", 0.75)
    assert g.source == "the only branch in Chhattisgarh (GST state 22 (Chhattisgarh))"


def test_without_our_gstin_every_branch_is_a_candidate(db, states):
    text = _bill(SELLER_MUMBAI, "Bill To: Demo Housing Finance\nNear Bus Stand, Kota 324001")
    assert _guess(db, text, None).name == "KOTA"
    assert _guess(db, text, "09NOTAGSTIN").name == "KOTA"  # an unreadable GSTIN: as before
