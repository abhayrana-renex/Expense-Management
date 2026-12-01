"""Drafts: saved without submitting, listed under Drafts, private to their owner, editable,
and refused only for reasons the person is told about (the UI points at the line).

Regression: saving a draft whose head was retired, or that repeats an invoice, used to look
like nothing happened. The server's answers below are what the form shows.
"""

import uuid

from sqlalchemy import select

from app.models import ExpenseType


def _drafts(api, user):
    r = api.get(user, "/api/expenses", params={"mine": True, "status": "DRAFT", "page_size": 100})
    assert r.status_code == 200, r.text
    return r


def _bill(no: str, amount: str = "1000.00", **extra) -> dict:
    return {
        "expense_date": "2026-10-01",
        "description": "Bill",
        "taxable_amount": amount,
        "bill_number": no,
        **extra,
    }


def _create(api, user, items, type_code="TRAVEL", **extra):
    body = {
        "expense_type_id": api.lookup(user, "expense-types", type_code),
        "items": items,
        **extra,
    }
    return api.post(user, "/api/expenses", json=body)


def test_saved_draft_is_listed_under_drafts_and_counted(api):
    before = int(_drafts(api, "user1").headers["X-Total-Count"])
    kpi_before = api.get("user1", "/api/dashboard/summary").json()["kpis"]["my_drafts"]
    exp = api.new_expense("user1", ["1250.00"], with_bills=False)

    assert exp["status"] == "DRAFT" and exp["submitted_at"] is None
    listed = _drafts(api, "user1")
    assert int(listed.headers["X-Total-Count"]) == before + 1
    assert listed.json()[0]["id"] == exp["id"]  # newest first
    assert listed.json()[0]["current_approver"] is None
    assert api.get("user1", "/api/dashboard/summary").json()["kpis"]["my_drafts"] == kpi_before + 1
    pending = api.get("user1", "/api/expenses", params={"mine": True, "status": "PENDING"}).json()
    assert exp["id"] not in [e["id"] for e in pending]


def test_draft_is_private_and_in_nobodys_queue(api):
    exp = api.new_expense("user1", ["500.00"], with_bills=False)
    assert api.get("user2", f"/api/expenses/{exp['id']}").status_code == 404
    for approver in ("approver1", "approver2", "approver3", "mdpay"):
        queue = api.get(approver, "/api/approvals/queue", params={"page_size": 200}).json()
        assert exp["id"] not in [e["id"] for e in queue], approver


def test_draft_can_be_saved_again_and_keeps_its_number(api):
    exp = api.new_expense("user1", ["500.00"], with_bills=False)
    body = {
        "expense_type_id": exp["expense_type"]["id"],
        "version": exp["version"],
        "items": [{**_bill(exp["items"][0]["bill_number"], "750.00"), "id": exp["items"][0]["id"]}],
    }
    r = api.put("user1", f"/api/expenses/{exp['id']}", json=body)
    assert r.status_code == 200, r.text
    saved = r.json()
    assert (saved["expense_no"], saved["status"], saved["total_amount"]) == (
        exp["expense_no"],
        "DRAFT",
        "750.00",
    )
    # The old version can't overwrite the new one.
    assert api.put("user1", f"/api/expenses/{exp['id']}", json=body).status_code == 409


def test_draft_needs_an_expense_head(api):
    r = api.post("user1", "/api/expenses", json={"items": [_bill("NOHEAD-1")]})
    assert r.status_code == 422
    assert r.json()["code"] == "VALIDATION_ERROR"
    assert [(e["loc"], e["type"]) for e in r.json()["errors"]] == [
        (["body", "expense_type_id"], "missing")
    ]


def test_retired_head_cannot_start_a_draft(api, db):
    travel = db.execute(select(ExpenseType).where(ExpenseType.code == "TRAVEL")).scalar_one()
    travel.is_active = False
    db.flush()
    r = api.post(
        "user1", "/api/expenses", json={"expense_type_id": travel.id, "items": [_bill("RET-1")]}
    )
    assert r.status_code == 422
    assert r.json()["errors"] == [{"field": "expense_type_id"}]


def test_draft_on_a_retired_head_says_what_to_do(api, db):
    """The old categories were retired by the delegation sheet: drafts on them must say so."""
    exp = api.new_expense("user1", ["900.00"])
    travel = db.execute(select(ExpenseType).where(ExpenseType.code == "TRAVEL")).scalar_one()
    travel.is_active = False
    db.flush()

    check = api.post("user1", f"/api/expenses/{exp['id']}/validate").json()
    assert check["can_submit"] is False
    (issue,) = [i for i in check["issues"] if i["code"] == "INACTIVE_MASTER"]
    assert issue["field"] == "expense_type_id"
    assert issue["message"] == (
        f"'{travel.name}' is no longer an expense head - edit the draft and choose a current "
        "expense head"
    )
    assert api.post("user1", f"/api/expenses/{exp['id']}/submit").status_code == 422

    # Choosing a current head fixes it; the draft and its bills are kept.
    body = {
        "expense_type_id": api.lookup("user1", "expense-types", "OFFICE"),
        "version": exp["version"],
        "items": [{**_bill(exp["items"][0]["bill_number"], "900.00"), "id": exp["items"][0]["id"]}],
    }
    saved = api.put("user1", f"/api/expenses/{exp['id']}", json=body)
    assert saved.status_code == 200, saved.text
    submitted = api.post("user1", f"/api/expenses/{exp['id']}/submit")
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"].startswith("PENDING_")


def test_duplicate_invoice_is_refused_with_the_line_to_fix(api):
    """The form scrolls to errors[].line_no, so the server must name it."""
    no = f"DUP-{uuid.uuid4().hex[:6]}"
    first = _create(api, "user1", [_bill(no, supplier_gstin="27AAACT1234B1ZZ")])
    assert first.status_code == 201, first.text
    user2_drafts = int(_drafts(api, "user2").headers["X-Total-Count"])

    again = _create(
        api, "user2", [_bill("OTHER-1"), _bill(no.lower(), supplier_gstin="27AAACT1234B1ZZ")]
    )
    assert again.status_code == 422
    body = again.json()
    assert body["code"] == "DUPLICATE_INVOICE"
    assert [(e["line_no"], e["expense_no"]) for e in body["errors"]] == [
        (2, first.json()["expense_no"])
    ]
    assert "Demo Employee One's expense" in body["detail"]  # whose claim it is, not just "taken"
    # Nothing was saved - not even the good line: user2 has no new draft.
    assert int(_drafts(api, "user2").headers["X-Total-Count"]) == user2_drafts


def test_same_number_from_another_company_saves(api):
    no = f"INV-{uuid.uuid4().hex[:6]}"
    assert _create(api, "user1", [_bill(no, supplier_gstin="27AAACT1234B1ZZ")]).status_code == 201
    other = _create(api, "user2", [_bill(no, supplier_gstin="07AAACU5678C1ZA")])
    assert other.status_code == 201, other.text


def test_cancelled_draft_frees_its_invoice(api):
    no = f"FREE-{uuid.uuid4().hex[:6]}"
    first = _create(api, "user1", [_bill(no, supplier_name="Acme Traders")]).json()
    r = api.post(
        "user1",
        f"/api/expenses/{first['id']}/cancel",
        json={"comment": "Wrong claim", "version": first["version"]},
    )
    assert r.status_code == 200, r.text
    assert _create(api, "user2", [_bill(no, supplier_name="ACME TRADERS")]).status_code == 201
