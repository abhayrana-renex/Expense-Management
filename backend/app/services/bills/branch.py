"""Which of our branches a bill is for, from the address printed on it.

A bill addressed to a branch names its town or locality ("Bill to: Demo Housing Finance,
Shop 4, Station Road, Kota"). Branch names in FAR are mostly that town ("KOTA", "LOWER
PAREL", "DELHI - VASANT KUNJ"), so the bill's words are matched against them:

0. Our GSTIN on the bill names the state (09 = Uttar Pradesh): only branches of that state
   (branch_profiles.state_code) are candidates, and a named one is near-certain.
1. The buyer's part of the bill first: the lines under "Bill to / Ship to / Consignee /
   Customer / Consumer / Details of receiver", and the lines around our own GSTIN.
2. Otherwise anywhere on the bill except the seller's letterhead (the top lines and the
   lines around the seller's GSTIN), so a vendor's own city never picks the branch.
3. Nothing matched: the fallback branch (BILL_FALLBACK_BRANCH, the Head Office), else none.

Whole words only ("PALI" never matches "Palika"); the longest name wins ("LOWER PAREL"
before "MUMBAI" on "Lower Parel, Mumbai"); "JAIPUR" before "JAIPUR2" on "Jaipur". The
branch is only suggested: the form shows where it came from and the person can change it.
"""

import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Branch
from app.services.bills import gstin as gst
from app.services.bills import parser

BUYER = re.compile(
    parser.BUYER_CTX.pattern
    + r"|consumer|subscriber|service\s*address|installation\s*address|delivery\s*address|"
    r"premises|place\s*of\s*(?:delivery|service)",
    re.I,
)
BLOCK_LINES = 6  # an address block rarely runs longer
HEADER_LINES = 3  # the seller's letterhead
MIN_WORD = 4  # shorter names ("HO") are too easy to find by accident
MIN_GLUED = 6  # OCR that runs words together ("TONKROADJAIPUR"): only longer names
# The seller's details, even inside the "Bill to" block: bank, jurisdiction, offices, CIN.
SELLER_ONLY = re.compile(
    r"jurisdiction|\bbank\b|ifsc|a/?c\s*no|account\s*no|regd|registered|branch\s*&|"
    r"corporate\s*(identity|office)|head\s*office|\bcin\b",
    re.I,
)
# Outside the "Bill to" block contact details are the seller's too: never our address.
SELLER_NOISE = re.compile(SELLER_ONLY.pattern + r"|\bpan\b|e-?mail|www\.|phone|\bmob(ile)?\b", re.I)
# Cities known by two names (renamed, or spelt both ways). Language, not company data: the
# branch names themselves come from FAR.
ALIASES = [
    {"GURGAON", "GURUGRAM"},
    {"MUMBAI", "BOMBAY"},
    {"PRAYAGRAJ", "ALLAHABAD"},
    {"VADODARA", "BARODA"},
    {"AHMADNAGAR", "AHMEDNAGAR", "AHILYANAGAR"},
    {"AYODHYA", "FAIZABAD"},
    {"BENGALURU", "BANGALORE"},
    {"KOLKATA", "CALCUTTA"},
    {"CHENNAI", "MADRAS"},
    {"PUNE", "POONA"},
    {"HIMATNAGAR", "HIMMATNAGAR"},
    {"KURUKSHETRA", "KURUSHETRA"},
    {"FATEHNAGAR", "FATEHNAGHAR"},
]
_ALIAS = {w: group for group in ALIASES for w in group}


@dataclass
class Guess:
    branch_id: int
    name: str
    confidence: float
    source: str


def _norm(text: str) -> str:
    return " " + " ".join(re.sub(r"[^A-Z0-9]+", " ", text.upper()).split()) + " "


def _phrases(name: str) -> set[str]:
    """How a branch can appear on a bill: "DELHI - VASANT KUNJ" -> the whole name and
    "VASANT KUNJ"; "JAIPUR2" -> "JAIPUR 2" and "JAIPUR"; "(NORTH + WEST)" is dropped."""
    base = re.sub(r"\(.*?\)", " ", name.upper())
    # After a dash comes the locality; the city before it is shared ("DELHI - ...").
    parts = {base, *re.split(r"\s+-\s+", base)[1:]}
    out = set()
    for part in parts:
        spaced = re.sub(r"(?<=[A-Z])(?=\d)", " ", part)
        for p in (spaced, re.sub(r"\s*\d+\s*$", "", spaced)):
            words = _norm(p).split()
            if len("".join(words)) < MIN_WORD:
                continue
            # Every spelling: "NEW GURGAON" -> also "NEW GURUGRAM".
            variants = [[]]
            for w in words:
                variants = [v + [alt] for v in variants for alt in sorted(_ALIAS.get(w, {w}))]
            out.update(f" {' '.join(v)} " for v in variants)
    return out


def _is_label(text: str) -> bool:
    """ "Bill To:", "Consumer Address", a column heading - not "customer" in the fine print."""
    for m in BUYER.finditer(text):
        before, after = text[: m.start()], text[m.end() :]
        if (
            not before.strip(" \"'(*-")
            or before.endswith("  ")
            or re.match(r"\s*([:\-]|$|name|details|address|id\b|no\b|code)", after, re.I)
        ):
            return True
    return False


def _buyer_lines(lines: list[str], buyer_gstin: str | None) -> list[str]:
    picked: set[int] = set()
    for i, line in enumerate(lines):
        text = parser.COPY_MARK.sub("", line)
        if _is_label(text):
            for j in range(i, min(len(lines), i + BLOCK_LINES + 1)):
                if j > i and parser.SELLER_CTX.search(lines[j]):
                    break  # the address block ended: the seller's details follow
                # Our PAN / e-mail / phone belong in the block; the seller's bank,
                # jurisdiction and registered office never do.
                if not SELLER_ONLY.search(lines[j]):
                    picked.add(j)
        if buyer_gstin and buyer_gstin in line.upper().replace(" ", ""):
            picked.update(range(max(0, i - 3), min(len(lines), i + 3)))
    return [lines[i] for i in sorted(picked)]


def _other_lines(lines: list[str], seller_idx: int) -> list[str]:
    """Everything but the seller's letterhead, its GSTIN block, and lines with the seller's
    own details (bank, jurisdiction, CIN / PAN with the address printed next to them)."""
    skip = set(range(HEADER_LINES))
    if seller_idx >= 0:
        skip.update(range(max(0, seller_idx - 3), seller_idx + 3))
    for i, line in enumerate(lines):
        if SELLER_NOISE.search(line):
            skip.update(range(max(0, i - 1), i + 3))
    return [ln for i, ln in enumerate(lines) if i not in skip]


def _best(
    text: str, branches: list[tuple[int, str]], glued: bool = False
) -> tuple[int, str] | None:
    """The branch named in this text: longest name first, then the exact name. `glued` also
    finds longer names inside words run together by OCR ("TONKROADJAIPUR302033")."""
    hay = _norm(text)
    squashed = hay.replace(" ", "")
    best: tuple[int, int, int, str] | None = None  # (length, exact, -id, name)
    for bid, name in branches:
        for phrase in _phrases(name):
            bare = phrase.replace(" ", "")
            # "JAIPUR3" is not inside "JAIPUR302033" (a PIN code follows the city).
            tail = r"(?!\d)" if bare[-1].isdigit() else ""
            if phrase in hay or (
                glued and len(bare) >= MIN_GLUED and re.search(re.escape(bare) + tail, squashed)
            ):
                key = (len(bare), int(_norm(name) == phrase), -bid, name)
                if best is None or key > best:
                    best = key
    return (-best[2], best[3]) if best else None


def fallback(db: Session) -> tuple[int, str] | None:
    name = settings.BILL_FALLBACK_BRANCH.strip()
    if not name:
        return None
    row = db.execute(
        select(Branch.id, Branch.name)
        .where(func.upper(func.btrim(Branch.name)) == name.upper(), Branch.is_active)
        .order_by(Branch.id)
        .limit(1)
    ).first()
    return (row[0], row[1]) if row else None


def _state(buyer_gstin: str | None) -> tuple[str, str] | None:
    """(code, name) of the state the bill is addressed to: our GSTIN on it says where."""
    value = (buyer_gstin or "").strip().upper()
    if not gst.is_valid(value) or value[:2] not in gst.STATE_CODES:
        return None
    return value[:2], gst.STATE_CODES[value[:2]]


def guess(db: Session, text: str, buyer_gstin: str | None) -> Guess | None:
    """The branch a bill is for. With our GSTIN on the bill (09 = Uttar Pradesh) only that
    state's branches are candidates (branch_profiles.state_code), so "Lucknow" on a bill to
    09... is LUCKNOW for sure and a city in another state - the seller's, say - never wins.
    Without it, every branch is a candidate (as before)."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    home = fallback(db)
    rows = [
        (b.id, b.name, b.state_code)
        for b in db.execute(select(Branch).where(Branch.is_active)).scalars()
        if not home or b.id != home[0]  # the fallback is what "no match" means
    ]
    _, _, seller_idx = parser._gstin_roles(lines, settings.company_gstins)
    buyer = "\n".join(_buyer_lines(lines, buyer_gstin))
    other = "\n".join(_other_lines(lines, seller_idx))
    state = _state(buyer_gstin)
    in_state = [(i, n) for i, n, s in rows if state and s == state[0]]
    if in_state:
        code, name = state
        tag = f"GST state {code} ({name})"
        for part, glued, conf, source in (
            (buyer, False, 0.95, f"billing address + {tag}"),
            (buyer, True, 0.85, f"billing address + {tag} - check it"),
            (other, False, 0.8, f"name on the bill + {tag}"),
            (other, True, 0.7, f"name on the bill + {tag} - check it"),
        ):
            if hit := _best(part, in_state, glued):
                return Guess(hit[0], hit[1], conf, source)
        if len(in_state) == 1:
            return Guess(*in_state[0], 0.75, f"the only branch in {name} ({tag})")
        if home:
            return Guess(
                home[0],
                home[1],
                0.3,
                f"{tag}: {len(in_state)} branches there, none named on the bill",
            )
        return None
    branches = [(i, n) for i, n, _ in rows]
    for part, glued, conf, source in (
        (buyer, False, 0.85, "billing address on the bill"),
        (buyer, True, 0.7, "billing address on the bill (words run together) - check it"),
        (other, False, 0.5, "an address on the bill - check it"),
    ):
        hit = _best(part, branches, glued)
        if hit:
            return Guess(hit[0], hit[1], conf, source)
    if home:
        return Guess(home[0], home[1], 0.3, "no branch named on the bill")
    return None
