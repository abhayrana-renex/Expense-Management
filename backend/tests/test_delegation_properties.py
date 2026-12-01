"""The delegation rule, checked on hundreds of random matrices and amounts.

Each check below is one sentence of the rule as the business states it, not a copy of the
code. Matrices are random but valid (what the API would accept), amounts sit on and either
side of every limit, and the seed is fixed so any failure can be replayed. Change SEED (or
set DELEGATION_SEED) to explore other matrices; the rule must hold for all of them.
"""

import os
import random
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.services.delegation_service import Cell, check_order
from app.services.routing_service import _head_cells

SEED = int(os.environ.get("DELEGATION_SEED", "20261201"))
MATRICES = 400
P = Decimal("0.01")


def _matrix(rng: random.Random) -> list[SimpleNamespace]:
    """HOD / CFO / MD cells, shaped like the company sheet (limits rise with the level)."""
    while True:
        cells = []
        for rank, name in ((2, "HOD"), (3, "CFO"), (4, "MD")):
            mode = rng.choices(["LIMIT", "ACTUAL", "POLICY", "NIL", "NA"], [6, 2, 1, 1, 1])[0]
            amount = Decimal(rng.choice([5, 10, 25, 50, 100, 150, 200, 500, 1000])) * 1000
            level = SimpleNamespace(rank=rank, name=name, code=name, is_active=True)
            cells.append(
                SimpleNamespace(
                    level=level, mode=mode, limit_amount=amount if mode == "LIMIT" else None
                )
            )
        try:
            check_order([(c.level, Cell(c.mode, c.limit_amount)) for c in cells])
        except ValueError:
            continue  # the API refuses such a matrix
        return cells


def _amounts(rng: random.Random, cells) -> list[Decimal]:
    out = [P, Decimal(rng.randint(1, 2_000_000))]
    for c in cells:
        if c.limit_amount is not None:
            out += [c.limit_amount - P, c.limit_amount, c.limit_amount + P]
    return out


def _route(cells, total: Decimal):
    expense = SimpleNamespace(total_amount=total, expense_type=SimpleNamespace(name="Head"))
    return _head_cells(expense, cells)


def _cases():
    rng = random.Random(SEED)
    for _ in range(MATRICES):
        cells = _matrix(rng)
        for total in _amounts(rng, cells):
            yield cells, total


def _show(cells, total) -> str:
    return f"total {total}: " + ", ".join(
        f"{c.level.name}={c.mode}{'' if c.limit_amount is None else ' ' + str(c.limit_amount)}"
        for c in cells
    )


def _may_approve(c, total: Decimal) -> bool:
    """May this level approve this amount on its own authority?"""
    return c.mode in ("ACTUAL", "POLICY") or (c.mode == "LIMIT" and total <= c.limit_amount)


def _ends(c, total: Decimal) -> bool:
    """Does this level close the route (a covering limit, or 'as per policy')?"""
    return c.mode == "POLICY" or (c.mode == "LIMIT" and total <= c.limit_amount)


def test_cases_cover_every_shape():
    """The random set really contains the interesting matrices and amounts."""
    seen = set()
    for cells, total in _cases():
        on = [c for c in cells if c.mode not in ("NIL", "NA")]
        seen.add("all-off" if not on else "on")
        seen.update(f"{c.level.name}:{c.mode}" for c in cells)
        seen.update("on-limit" for c in cells if c.limit_amount == total)
        seen.update("over-top" for c in on[-1:] if c.mode == "LIMIT" and total > c.limit_amount)
    assert {
        "all-off",
        "on-limit",
        "over-top",
        "HOD:NIL",
        "CFO:ACTUAL",
        "MD:POLICY",
        "HOD:LIMIT",
        "MD:NA",
    } <= seen


def test_the_rule_holds_for_every_matrix_and_amount():
    checked = 0
    for cells, total in _cases():
        on = [c for c in cells if c.mode not in ("NIL", "NA")]
        why = _show(cells, total)
        try:
            route = _route(cells, total)
        except AppError as err:
            if not on:
                # Nobody in the portal holds authority: NIL / NA at every level.
                assert err.code == "NO_APPROVAL_MAPPING", why
                continue
            # Refused only when no one on the route may approve that much: no policy level,
            # every limit below the total, and the top level has a limit (it isn't Actual).
            assert err.code == "AMOUNT_EXCEEDS_APPROVAL_LIMIT", why
            assert not any(_ends(c, total) for c in on), why
            assert on[-1].mode == "LIMIT" and total > on[-1].limit_amount, why
            continue
        checked += 1
        assert on, why
        ranks = [c.level.rank for c in route]
        # Levels go up in order, once each, and NIL / NA never approve.
        assert ranks == sorted(set(ranks)) and all(c in on for c in route), why
        # The first level on the route always sees the claim.
        assert route[0] is on[0], why
        # After it, a level whose limit the total is above is left out.
        assert all(_may_approve(c, total) for c in route[1:]), why
        # It ends at a level that may approve the whole amount ...
        assert _may_approve(route[-1], total), why
        # ... and as soon as one closes it: nobody above a covering limit / policy level.
        closers = [c for c in route if _ends(c, total)]
        assert closers in ([], [route[-1]]), why
        # 'Actual' approves and passes it on: every Actual level up to the end is on it.
        last = route[-1].level.rank
        assert all(c in route for c in on if c.mode == "ACTUAL" and c.level.rank <= last), why
        # Nothing that could have closed it earlier was skipped.
        assert not any(_ends(c, total) for c in on if c.level.rank < last), why
        # Without a closer, everyone above the end is left out only for being over-limit.
        if not closers:
            above = [c for c in on if c.level.rank > last]
            assert all(c.mode == "LIMIT" and total > c.limit_amount for c in above), why
            assert not above, why  # (and then the claim would have been refused instead)
    assert checked > MATRICES  # most cases route; the refusals are checked above


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_bigger_amount_never_needs_fewer_top_levels(seed):
    """Raising the amount never lets the claim stop at a LOWER level than before."""
    rng = random.Random(SEED + seed)
    for _ in range(MATRICES // 4):
        cells = _matrix(rng)
        amounts = sorted(_amounts(rng, cells))
        tops = []
        for total in amounts:
            try:
                tops.append(_route(cells, total)[-1].level.rank)
            except AppError:
                tops.append(99)  # refused: above everyone
        assert tops == sorted(tops), _show(cells, amounts[-1])
