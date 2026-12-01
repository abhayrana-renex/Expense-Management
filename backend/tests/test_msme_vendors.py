"""MSME vendors: Yes unless someone says No, and a No is never lost.

The vendors here get a random MSME mix - about a third are NOT MSME - picked with a fixed seed,
so every run (and every failure) is reproducible. Change SEED to try another mix; the tests
must pass for any of them.
"""

import random
import uuid

import pytest
from sqlalchemy import select

from app.models import AuditLog

SEED = 20261201
N_VENDORS = 9


def _mix(seed: int = SEED, n: int = N_VENDORS) -> list[bool]:
    """is_msme per vendor: a random third are No (always at least one of each)."""
    rng = random.Random(seed)
    no = set(rng.sample(range(n), max(1, n // 3)))
    return [i not in no for i in range(n)]


@pytest.fixture()
def vendors(api) -> list[dict]:
    """N_VENDORS new vendors; those the mix says No are created with is_msme false."""
    tag = uuid.uuid4().hex[:6].upper()
    out = []
    for i, msme in enumerate(_mix()):
        body = {"name": f"MSME Mix {tag} {i:02d} Traders"}
        if not msme:
            body["is_msme"] = False  # the default is Yes: only a No is ever sent
        r = api.post("finadmin", "/api/masters/vendors", json=body)
        assert r.status_code == 201, r.text
        out.append(r.json())
    return out


def test_the_mix_is_random_but_reproducible():
    mix = _mix()
    assert mix == _mix()  # same seed, same vendors
    assert mix.count(False) == N_VENDORS // 3 and mix.count(True) == N_VENDORS - N_VENDORS // 3
    others = {tuple(_mix(seed)) for seed in range(20)}
    assert len(others) > 1  # it really is a random pick, not a fixed pattern


def test_each_vendor_keeps_its_own_msme_status(api, vendors):
    expected = {v["id"]: msme for v, msme in zip(vendors, _mix(), strict=True)}
    assert {v["id"]: v["is_msme"] for v in vendors} == expected  # as created
    tag = vendors[0]["name"].split()[2]
    listed = api.get("user1", "/api/masters/vendors", params={"q": tag, "page_size": 200}).json()
    assert {v["id"]: v["is_msme"] for v in listed} == expected  # as everyone reads them
    for vid, msme in expected.items():
        assert api.get("user1", f"/api/masters/vendors/{vid}").json()["is_msme"] is msme


def test_other_edits_never_turn_a_no_back_into_yes(api, vendors):
    not_msme = next(v for v, msme in zip(vendors, _mix(), strict=True) if not msme)
    r = api.patch(
        "finadmin",
        f"/api/masters/vendors/{not_msme['id']}",
        json={"contact_info": "accounts@example.com", "pan": "AAACT1234B"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["is_msme"] is False
    assert r.json()["pan"] == "AAACT1234B"


@pytest.mark.parametrize("to", [False, True])
def test_msme_change_is_saved_and_audited(api, db, vendors, to):
    vendor = next(v for v, msme in zip(vendors, _mix(), strict=True) if msme is not to)
    r = api.patch("finadmin", f"/api/masters/vendors/{vendor['id']}", json={"is_msme": to})
    assert r.status_code == 200, r.text
    assert r.json()["is_msme"] is to
    details = (
        db.execute(
            select(AuditLog.details)
            .where(AuditLog.action == "MASTER_UPDATED", AuditLog.entity_id == str(vendor["id"]))
            .order_by(AuditLog.id.desc())
        )
        .scalars()
        .first()
    )
    assert details["is_msme"] == [not to, to]
    assert details["shared_with_far"] is True


def test_employees_cannot_change_msme(api, vendors):
    r = api.patch("user1", f"/api/masters/vendors/{vendors[0]['id']}", json={"is_msme": False})
    assert r.status_code == 403
    assert (
        api.get("user1", f"/api/masters/vendors/{vendors[0]['id']}").json()["is_msme"]
        is (vendors[0]["is_msme"])
    )


def test_claim_lines_keep_yes_no_and_not_stated(api, vendors):
    """One line per vendor, MSME as on the vendor; plus a line where nobody said."""
    mix = _mix()
    items = [
        {
            "expense_date": "2026-10-01",
            "description": f"Bill {i}",
            "taxable_amount": "100.00",
            "bill_number": f"MX-{uuid.uuid4().hex[:8]}",
            "vendor_id": v["id"],
            "supplier_msme": msme,
        }
        for i, (v, msme) in enumerate(zip(vendors, mix, strict=True))
    ]
    items.append(
        {
            "expense_date": "2026-10-01",
            "description": "Cash bill",
            "taxable_amount": "50.00",
            "bill_number": f"MX-{uuid.uuid4().hex[:8]}",
        }
    )
    body = {"expense_type_id": api.lookup("user1", "expense-types", "OFFICE"), "items": items}
    r = api.post("user1", "/api/expenses", json=body)
    assert r.status_code == 201, r.text
    exp = r.json()
    assert [i["supplier_msme"] for i in exp["items"]] == [*mix, None]
    assert exp["total_amount"] == f"{100 * len(mix) + 50}.00"

    # A full re-save (as the form does) keeps every answer, including No.
    again = api.put(
        "user1",
        f"/api/expenses/{exp['id']}",
        json={
            **body,
            "version": exp["version"],
            "items": [
                {**src, "id": saved["id"]} for src, saved in zip(items, exp["items"], strict=True)
            ],
        },
    )
    assert again.status_code == 200, again.text
    assert [i["supplier_msme"] for i in again.json()["items"]] == [*mix, None]
    shown = api.get("user1", f"/api/expenses/{exp['id']}").json()
    assert [i["supplier_msme"] for i in shown["items"]] == [*mix, None]
