"""Command line: python -m app.cli <command>."""

import argparse
import json
import sys
from pathlib import Path

from app.core.database import SessionLocal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed", help="Reference data + super admin (idempotent)")
    sub.add_parser("seed-demo", help="Demo masters, users and approval rules (idempotent)")
    sub.add_parser("bill-months", help="Ensure previous/current/next FY bill months exist")
    sub.add_parser("verify-audit", help="Verify the audit log hash chain")
    exp = sub.add_parser("export-openapi", help="Write the OpenAPI contract to a file")
    exp.add_argument("--out", default="../docs/openapi.json")
    imp = sub.add_parser(
        "import-delegation",
        help="Import expense heads + delegation matrix from the company sheet (.xlsx / .csv)",
    )
    imp.add_argument("file", help="e.g. imports/delegation_matrix.xlsx (keep it in imports/)")
    imp.add_argument(
        "--levels", default="L1,L2,L3", help="Level codes of the value columns, in order"
    )
    imp.add_argument("--apply", action="store_true", help="Save (default: dry run)")
    imp.add_argument(
        "--deactivate-others",
        action="store_true",
        help="Deactivate active heads that are not on the sheet",
    )
    gst_imp = sub.add_parser(
        "import-vendor-gst",
        help="Add a vendor's GSTINs (every GSTIN in an .xlsx / .csv / .txt) to the vendor master",
    )
    gst_imp.add_argument("file", help="e.g. imports/airtel_gstins.xlsx (keep it in imports/)")
    gst_imp.add_argument("--vendor-id", type=int, required=True, help="FAR vendor (partner) id")
    gst_imp.add_argument("--apply", action="store_true", help="Save (default: dry run)")
    gst_list = sub.add_parser(
        "import-vendor-gst-list",
        help="Load the vendor GST list (PARTY_NAME, GST_NO; .xlsx / .csv) into the vendor master",
    )
    gst_list.add_argument("file", help="e.g. imports/vendor_gst_list.xlsx (keep it in imports/)")
    gst_list.add_argument(
        "--release-vendor-id",
        type=int,
        default=None,
        help="Vendor whose earlier GSTINs this list replaces (moved or switched off)",
    )
    gst_list.add_argument(
        "--create-missing",
        action="store_true",
        help="Create each listed party that is not a FAR vendor (as a new FAR vendor)",
    )
    gst_list.add_argument("--apply", action="store_true", help="Save (default: dry run)")
    states = sub.add_parser(
        "set-branch-states",
        help="Set each branch's GST state code and city (BRANCH, STATE_CODE, CITY .csv)",
    )
    states.add_argument("file", help="e.g. imports/branch_states.csv (keep it in imports/)")
    states.add_argument("--apply", action="store_true", help="Save (default: dry run)")
    args = parser.parse_args(argv)

    if args.command == "set-branch-states":
        from app.services import branch_states

        with SessionLocal() as db:
            print("\n".join(branch_states.run(db, Path(args.file), args.apply, _admin(db))))
        return 0
    if args.command == "import-vendor-gst-list":
        from app.services import vendor_gst_list

        with SessionLocal() as db:
            try:
                report = vendor_gst_list.run(
                    db,
                    Path(args.file),
                    args.apply,
                    _admin(db),
                    args.release_vendor_id,
                    args.create_missing,
                )
            except ValueError as err:
                db.rollback()
                print(err, file=sys.stderr)
                return 1
        print("\n".join(report))
        return 0
    if args.command == "import-delegation":
        return _import_delegation(args)
    if args.command == "import-vendor-gst":
        return _import_vendor_gst(args)

    if args.command == "export-openapi":
        from app.main import app

        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Wrote {out}")
        return 0

    from app import seed
    from app.services import audit_service, config_service

    with SessionLocal() as db:
        if args.command == "seed":
            seed.seed_reference(db)
            print("Reference data seeded")
        elif args.command == "seed-demo":
            seed.seed_demo(db)
            print("Demo data seeded")
        elif args.command == "bill-months":
            created = config_service.ensure_bill_months(db)
            db.commit()
            print(f"Created {created} bill months")
        elif args.command == "verify-audit":
            result = audit_service.verify_chain(db)
            print(json.dumps(result))
            return 0 if result["valid"] else 1
    return 0


def _admin(db):
    from sqlalchemy import select

    from app.core.config import settings
    from app.models import User

    return (
        db.execute(select(User).where(User.username == settings.SEED_ADMIN_USERNAME.lower()))
        .unique()
        .scalar_one_or_none()
    )


def _import_vendor_gst(args: argparse.Namespace) -> int:
    from app.services import vendor_gst_import

    with SessionLocal() as db:
        try:
            report = vendor_gst_import.run(
                db, Path(args.file), args.vendor_id, args.apply, _admin(db)
            )
        except ValueError as err:
            db.rollback()
            print(err, file=sys.stderr)
            return 1
    print("\n".join(report))
    return 0


def _import_delegation(args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from app.core.config import settings
    from app.models import User
    from app.services import delegation_import

    with SessionLocal() as db:
        actor = (
            db.execute(select(User).where(User.username == settings.SEED_ADMIN_USERNAME.lower()))
            .unique()
            .scalar_one_or_none()
        )
        try:
            report = delegation_import.run(
                db,
                Path(args.file),
                [c.strip().upper() for c in args.levels.split(",") if c.strip()],
                args.apply,
                args.deactivate_others,
                actor,
            )
        except ValueError as err:
            db.rollback()
            print(err, file=sys.stderr)
            return 1
    print("\n".join(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
