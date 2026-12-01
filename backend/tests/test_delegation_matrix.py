"""Delegation matrix per expense head: HOD -> CFO -> MD, by the head's own limits.

The walk goes up the levels in order and leaves out NIL / NA. The first level always sees the
claim; after it, a level whose limit the total is above is left out. It ends at the first limit
that covers the total or at the first 'As per Policy' level; 'Actual' approves and never ends it.
The approver at each level is the department's own (e.g. its HOD).
"""

from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models import (
    ApprovalLevel,
    ApprovalRule,
    AuditLog,
    ExpenseHeadLimit,
    ExpenseType,
    User,
)
from app.services import delegation_import
from app.services.delegation_service import inr, parse_cell

HOD, CFO, MD = "approver2", "approver3", "mdpay"


@pytest.fixture()
def org(db):
    """user1's department: HOD approver2, CFO approver3, MD mdpay (no PO / Finance check)."""
    users = {u.username: u for u in db.execute(select(User)).unique().scalars()}
    levels = {lv.code: lv for lv in db.execute(select(ApprovalLevel)).scalars()}
    dept_id = users["user1"].effective_department_id
    for rule in (
        db.execute(select(ApprovalRule).where(ApprovalRule.department_id == dept_id))
        .unique()
        .scalars()
    ):
        rule.is_active = False
    db.flush()
    rules = {}
    for code, who in (("L1", HOD), ("L2", CFO), ("L3", MD)):
        rules[code] = ApprovalRule(
            department_id=dept_id,
            level_id=levels[code].id,
            approver_id=users[who].id,
            threshold_amount=Decimal("0"),
        )
        db.add(rules[code])
    db.flush()
    return {"users": users, "levels": levels, "dept_id": dept_id, "rules": rules}


def head(api, org, code: str, l1: str, l2: str, l3: str) -> int:
    r = api.post(
        "admin",
        "/api/masters/expense-types",
        json={"code": code, "name": f"Head {code}", "head_group": "Test heads"},
    )
    assert r.status_code == 201, r.text
    type_id = r.json()["id"]
    cells = []
    for lv, raw in zip(("L1", "L2", "L3"), (l1, l2, l3), strict=True):
        c = parse_cell(raw)
        cells.append(
            {
                "level_id": org["levels"][lv].id,
                "mode": c.mode,
                "limit_amount": None if c.amount is None else str(c.amount),
                "basis_text": c.basis,
            }
        )
    r = api.put("admin", f"/api/masters/expense-types/{type_id}/delegation", json={"limits": cells})
    assert r.status_code == 200, r.text
    return type_id


def route(api, expense_id, user="user1"):
    steps = api.get(user, f"/api/expenses/{expense_id}/route").json()
    return [(s["level"]["code"], s["status"]) for s in steps]


def approving(api, expense_id, user="user1"):
    return [c for c, s in route(api, expense_id, user) if s != "SKIPPED"]


@pytest.mark.parametrize(
    ("amount", "levels"),
    [
        ("10000.00", ["L1"]),  # within the HOD's 25,000
        ("25000.00", ["L1"]),  # the limit itself is included
        ("30000.00", ["L1", "L2"]),  # HOD, then the CFO (up to 50,000) is final
        ("80000.00", ["L1", "L3"]),  # above the CFO's 50,000: HOD, then MD (Actual)
    ],
)
def test_limits_walk_up_and_stop_at_the_first_that_covers(api, org, amount, levels):
    head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    exp = api.new_expense("user1", [amount], submit=True, type_code="T-ELEC")
    assert approving(api, exp["id"]) == levels
    assert exp["status"] == "PENDING_L1"


def test_actual_everywhere_means_all_three(api, org):
    head(api, org, "T-RENT", "Actuals", "Actuals", "Actuals")
    exp = api.new_expense("user1", ["1000.00"], submit=True, type_code="T-RENT")
    assert approving(api, exp["id"]) == ["L1", "L2", "L3"]


def test_nil_levels_are_left_out(api, org):
    head(api, org, "T-DATA", "NIL", "50,000", "Actual")
    exp = api.new_expense("user1", ["1000.00"], submit=True, type_code="T-DATA")
    assert approving(api, exp["id"]) == ["L2"]
    assert exp["status"] == "PENDING_L2"


def test_first_policy_level_is_final(api, org):
    head(api, org, "T-CONV", "As per Policy", "As per Policy", "As per Policy")
    head(api, org, "T-BONUS", "NIL", "NIL", "As per Policy")
    conv = api.new_expense("user1", ["900000.00"], submit=True, type_code="T-CONV")
    bonus = api.new_expense("user1", ["900000.00"], submit=True, type_code="T-BONUS")
    assert approving(api, conv["id"]) == ["L1"]
    assert approving(api, bonus["id"]) == ["L3"]


def test_above_every_limit_cannot_be_submitted(api, org):
    head(api, org, "T-FOREIGN", "NIL", "NIL", "2,00,000")
    exp = api.new_expense("user1", ["300000.00"], type_code="T-FOREIGN")
    r = api.post("user1", f"/api/expenses/{exp['id']}/submit")
    assert r.status_code == 422
    assert any(e["code"] == "AMOUNT_EXCEEDS_APPROVAL_LIMIT" for e in r.json()["errors"])


def test_na_everywhere_cannot_be_submitted(api, org):
    head(api, org, "T-CSR", "NA", "NA", "NA")
    exp = api.new_expense("user1", ["100.00"], type_code="T-CSR")
    check = api.post("user1", f"/api/expenses/{exp['id']}/validate").json()
    assert not check["can_submit"]
    assert any(i["code"] == "NO_APPROVAL_MAPPING" for i in check["issues"])


def test_route_preview_shows_the_heads_limit(api, org):
    head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    exp = api.new_expense("user1", ["30000.00"], type_code="T-ELEC")
    check = api.post("user1", f"/api/expenses/{exp['id']}/validate").json()
    assert [(s["level"], s["approval_limit"], s["note"]) for s in check["route"]] == [
        ("L1", "25000.00", "Up to ₹25,000"),
        ("L2", "50000.00", "Up to ₹50,000"),
    ]


def test_hods_own_bill_goes_to_the_next_level(api, org):
    head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    exp = api.new_expense(
        HOD, ["10000.00"], submit=True, type_code="T-ELEC", department_id=org["dept_id"]
    )
    assert route(api, exp["id"], HOD) == [("L1", "SKIPPED"), ("L2", "PENDING")]


def test_one_person_at_two_levels_approves_once(api, org, db):
    org["rules"]["L2"].approver_id = org["users"][HOD].id  # the HOD is also the CFO
    db.flush()
    head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    exp = api.new_expense("user1", ["30000.00"], submit=True, type_code="T-ELEC")
    assert route(api, exp["id"]) == [("L1", "SKIPPED"), ("L2", "PENDING")]
    r = api.act(HOD, exp["id"], "approve")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"


@pytest.mark.parametrize(
    ("amount", "levels"),
    [
        ("40000.00", ["L1"]),  # HOD's 50,000 covers it
        ("120000.00", ["L1", "L2"]),  # HOD sees it, CFO's 1,50,000 covers it
        ("300000.00", ["L1", "L3"]),  # above the CFO's limit: HOD, then straight to the MD
    ],
)
def test_recruitment_levels_above_their_limit_are_left_out(api, org, amount, levels):
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    exp = api.new_expense("user1", [amount], submit=True, type_code="T-RECR")
    assert approving(api, exp["id"]) == levels


@pytest.mark.parametrize(
    ("amount", "levels"),
    [
        ("50000.00", ["L1"]),  # exactly the HOD's limit: the HOD alone
        ("50000.01", ["L1", "L2"]),  # one paisa above it: the CFO too
        ("150000.00", ["L1", "L2"]),  # exactly the CFO's limit
        ("150000.01", ["L1", "L3"]),  # one paisa above: CFO left out, MD approves
        ("500000.00", ["L1", "L3"]),  # exactly the MD's limit
    ],
)
def test_limits_are_inclusive_to_the_paisa(api, org, amount, levels):
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    exp = api.new_expense("user1", [amount], submit=True, type_code="T-RECR")
    assert approving(api, exp["id"]) == levels


def test_one_paisa_above_the_top_limit_is_refused(api, org):
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    exp = api.new_expense("user1", ["500000.01"], type_code="T-RECR")
    r = api.post("user1", f"/api/expenses/{exp['id']}/submit")
    assert r.status_code == 422
    (err,) = [e for e in r.json()["errors"] if e["code"] == "AMOUNT_EXCEEDS_APPROVAL_LIMIT"]
    assert "₹5,00,000.01" in err["message"] and "up to ₹5,00,000" in err["message"]
    assert api.get("user1", f"/api/expenses/{exp['id']}").json()["status"] == "DRAFT"


def test_each_step_goes_to_that_levels_person(api, org):
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    exp = api.new_expense("user1", ["120000.00"], submit=True, type_code="T-RECR")
    steps = api.get("user1", f"/api/expenses/{exp['id']}/route").json()
    ids = {u: org["users"][u].id for u in (HOD, CFO)}
    assert [(s["level"]["code"], s["approver"]["id"], s["status"]) for s in steps] == [
        ("L1", ids[HOD], "PENDING"),
        ("L2", ids[CFO], "WAITING"),
    ]

    # Only the person whose turn it is sees it in their queue.
    def queued(who):
        return exp["id"] in [e["id"] for e in api.get(who, "/api/approvals/queue").json()]

    assert queued(HOD) and not queued(CFO)
    # Before their turn the CFO can't act on it - or even see it (out of scope = 404).
    early = api.act(CFO, exp["id"], "approve")
    assert (early.status_code, early.json()["code"]) == (404, "NOT_FOUND")
    assert api.act(HOD, exp["id"], "approve").json()["status"] == "PENDING_L2"
    assert queued(CFO) and not queued(HOD)


def test_same_head_goes_to_each_departments_own_hod(api, org, db):
    """The matrix says HOW FAR; the department says WHO (its own HOD)."""
    users, levels = org["users"], org["levels"]
    other = users["user2"].effective_department_id
    assert other != org["dept_id"]
    for rule in (
        db.execute(select(ApprovalRule).where(ApprovalRule.department_id == other))
        .unique()
        .scalars()
    ):
        rule.is_active = False
    for code, who in (("L1", "approver1"), ("L2", CFO), ("L3", MD)):
        db.add(
            ApprovalRule(
                department_id=other,
                level_id=levels[code].id,
                approver_id=users[who].id,
                threshold_amount=Decimal("0"),
            )
        )
    db.flush()
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    mine = api.new_expense("user1", ["40000.00"], submit=True, type_code="T-RECR")
    theirs = api.new_expense("user2", ["40000.00"], submit=True, type_code="T-RECR")
    first = {
        e["id"]: api.get(u, f"/api/expenses/{e['id']}/route").json()[0]["approver"]["id"]
        for u, e in (("user1", mine), ("user2", theirs))
    }
    assert first == {mine["id"]: users[HOD].id, theirs["id"]: users["approver1"].id}


def test_department_without_a_cfo_cannot_route_a_bill_that_needs_one(api, org, db):
    db.delete(org["rules"]["L2"])
    db.flush()
    head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    exp = api.new_expense("user1", ["120000.00"], type_code="T-RECR")
    r = api.post("user1", f"/api/expenses/{exp['id']}/submit")
    assert r.status_code == 422
    assert any(e["code"] == "NO_APPROVAL_MAPPING" for e in r.json()["errors"])
    # A bill the HOD alone may approve still goes through.
    small = api.new_expense("user1", ["40000.00"], submit=True, type_code="T-RECR")
    assert approving(api, small["id"]) == ["L1"]


def test_submitted_claims_keep_their_route_when_the_matrix_changes(api, org):
    type_id = head(api, org, "T-RECR", "50,000", "1,50,000", "5,00,000")
    before = api.new_expense("user1", ["120000.00"], submit=True, type_code="T-RECR")
    raised = {
        "limits": [
            {"level_id": org["levels"]["L1"].id, "mode": "LIMIT", "limit_amount": "125000.00"}
        ]
    }
    r = api.put("admin", f"/api/masters/expense-types/{type_id}/delegation", json=raised)
    assert r.status_code == 200, r.text
    after = api.new_expense("user1", ["120000.00"], submit=True, type_code="T-RECR")
    assert approving(api, before["id"]) == ["L1", "L2"]  # routed under the old cell
    assert approving(api, after["id"]) == ["L1"]  # the HOD's new limit covers it


def test_first_level_on_the_route_always_sees_it(api, org):
    head(api, org, "T-CLOUD", "NIL", "5,00,000", "10,00,000")  # no HOD: the CFO comes first
    exp = api.new_expense("user1", ["800000.00"], submit=True, type_code="T-CLOUD")
    assert approving(api, exp["id"]) == ["L2", "L3"]


def test_full_walk_hod_cfo_md(api, org):
    head(api, org, "T-RENT", "Actuals", "Actuals", "Actuals")
    exp = api.new_expense("user1", ["80000.00"], submit=True, type_code="T-RENT")
    for who, nxt in ((HOD, "PENDING_L2"), (CFO, "PENDING_L3"), (MD, "APPROVED")):
        r = api.act(who, exp["id"], "approve")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == nxt


def test_changing_a_cell_keeps_the_old_one_and_is_audited(api, org, db):
    type_id = head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    body = {
        "limits": [
            {"level_id": org["levels"]["L1"].id, "mode": "LIMIT", "limit_amount": "30000.00"}
        ]
    }
    r = api.put("admin", f"/api/masters/expense-types/{type_id}/delegation", json=body)
    assert r.status_code == 200, r.text
    assert [c["limit_amount"] for c in r.json()["limits"]] == ["30000.00", "50000.00", None]
    rows = db.execute(
        select(ExpenseHeadLimit.limit_amount, ExpenseHeadLimit.is_active).where(
            ExpenseHeadLimit.expense_type_id == type_id,
            ExpenseHeadLimit.level_id == org["levels"]["L1"].id,
        )
    ).all()
    assert sorted((str(a), act) for a, act in rows) == [("25000.00", False), ("30000.00", True)]
    audit = db.execute(
        select(AuditLog.details).where(
            AuditLog.action == "EXPENSE_HEAD_LIMITS_CHANGED", AuditLog.entity_id == str(type_id)
        )
    ).scalars()
    assert {
        "source": "portal",
        "before": {"L1": "25000.00"},
        "after": {"L1": "30000.00"},
    }.items() <= (list(audit)[-1].items())


def test_delegation_rules(api, org):
    type_id = head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    url = f"/api/masters/expense-types/{type_id}/delegation"
    lower = {
        "limits": [
            {"level_id": org["levels"]["L2"].id, "mode": "LIMIT", "limit_amount": "10000.00"}
        ]
    }
    assert api.put("admin", url, json=lower).status_code == 422  # CFO below the HOD
    no_amount = {"limits": [{"level_id": org["levels"]["L1"].id, "mode": "LIMIT"}]}
    assert api.put("admin", url, json=no_amount).status_code == 422
    amount_on_actual = {
        "limits": [{"level_id": org["levels"]["L3"].id, "mode": "ACTUAL", "limit_amount": "1.00"}]
    }
    assert api.put("admin", url, json=amount_on_actual).status_code == 422
    assert api.put("admin", url, json={"limits": []}).status_code == 422
    ok = {"limits": [{"level_id": org["levels"]["L1"].id, "mode": "NIL"}]}
    assert api.put("user1", url, json=ok).status_code == 403  # employees may not
    assert api.put("approver2", url, json=ok).status_code == 403  # nor may approvers
    # None of the refused calls changed anything.
    row = api.get("user1", f"/api/masters/expense-types/{type_id}").json()
    assert [c["limit_amount"] for c in row["limits"]] == ["25000.00", "50000.00", None]


def test_heads_list_carries_group_order_and_matrix(api, org):
    head(api, org, "T-ELEC", "25,000", "50,000", "Actual")
    rows = api.get("user1", "/api/masters/expense-types", params={"q": "T-ELEC"}).json()
    (row,) = [r for r in rows if r["code"] == "T-ELEC"]
    assert row["head_group"] == "Test heads"
    assert [(c["level"]["code"], c["mode"]) for c in row["limits"]] == [
        ("L1", "LIMIT"),
        ("L2", "LIMIT"),
        ("L3", "ACTUAL"),
    ]


# ---------- the sheet importer ----------

SHEET = """Delegation Matrix
S No,Item,Functional Head/HOD,CFO,MD
A.,Utility Expenses,,,
1,Water Expenses (sheet),"5,000","50,000",Actual
2,Broadband Charges (sheet),"10,000","25,000",Actual
B.,Payroll Expenses,,,
1,Gratuity (sheet),As per Computed Liability,As per Computed Liability,As per Computed Liability
2,CSR (sheet),NA,NA,NA
"""


def _sheet(tmp_path: Path, text: str = SHEET) -> Path:
    path = tmp_path / "matrix.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_import_dry_run_saves_nothing(db, tmp_path):
    report = delegation_import.run(db, _sheet(tmp_path), ["L1", "L2", "L3"], False, False, None)
    assert "DRY RUN" in report[-1]
    assert db.execute(select(func.count()).where(ExpenseType.code == "A-01")).scalar() == 0


def test_import_creates_heads_and_matrix_once(db, tmp_path):
    path = _sheet(tmp_path)
    report = delegation_import.run(db, path, ["L1", "L2", "L3"], True, False, None)
    assert "4 new" in report[-1], report
    water = db.execute(select(ExpenseType).where(ExpenseType.code == "A-01")).scalar_one()
    assert (water.name, water.head_group, water.sort_order) == (
        "Water Expenses (sheet)",
        "Utility Expenses",
        101,
    )
    assert sorted((c.level.code, c.mode, c.limit_amount) for c in water.limits) == [
        ("L1", "LIMIT", Decimal("5000.00")),
        ("L2", "LIMIT", Decimal("50000.00")),
        ("L3", "ACTUAL", None),
    ]
    gratuity = db.execute(select(ExpenseType).where(ExpenseType.code == "B-01")).scalar_one()
    assert {c.basis_text for c in gratuity.limits} == {"As per Computed Liability"}
    again = delegation_import.run(db, path, ["L1", "L2", "L3"], True, False, None)
    assert "0 new, 0 with matrix changes" in again[-1]


def test_import_deactivates_heads_not_on_the_sheet(db, tmp_path):
    delegation_import.run(db, _sheet(tmp_path), ["L1", "L2", "L3"], True, True, None)
    travel = db.execute(select(ExpenseType).where(ExpenseType.code == "TRAVEL")).scalar_one()
    assert travel.is_active is False


def test_import_refuses_a_bad_sheet(db, tmp_path):
    bad = SHEET.replace('"5,000","50,000"', '"50,000","5,000"').replace("NA,NA,NA", "NA,maybe,NA")
    with pytest.raises(ValueError) as err:
        delegation_import.run(db, _sheet(tmp_path, bad), ["L1", "L2", "L3"], True, False, None)
    assert "must be above" in str(err.value)
    assert "maybe" in str(err.value)
    assert db.execute(select(func.count()).where(ExpenseType.code == "A-01")).scalar() == 0


def test_indian_grouping():
    assert [inr(Decimal(v)) for v in ("999", "25000", "100000", "1000000", "1234.50")] == [
        "999",
        "25,000",
        "1,00,000",
        "10,00,000",
        "1,234.50",
    ]
