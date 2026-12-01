"""Expense heads with a delegation matrix.

* expense_types.head_group / sort_order: the section and order of the company's delegation
  sheet (e.g. "Utility Expenses", 1).
* expense_head_limits: per expense head and approval level, how far that level may approve:
  LIMIT (up to limit_amount), ACTUAL (any amount, the claim still goes on to the next level),
  POLICY (as per policy - this level is final), NIL / NA (not on the route).
  Never edited in place: a change deactivates the old row and adds a new one.

Additive only. FAR's tables are not touched.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("expense_types", sa.Column("head_group", sa.String(100)))
    op.add_column("expense_types", sa.Column("sort_order", sa.Integer()))
    op.create_table(
        "expense_head_limits",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("expense_type_id", sa.BigInteger(), nullable=False),
        sa.Column("level_id", sa.BigInteger(), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("limit_amount", sa.Numeric(14, 2)),
        sa.Column("basis_text", sa.String(100)),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_id", sa.BigInteger()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["expense_type_id"],
            ["expense_types.id"],
            name="fk_expense_head_limits_expense_type_id_expense_types",
        ),
        sa.ForeignKeyConstraint(
            ["level_id"], ["approval_levels.id"], name="fk_expense_head_limits_level_id_approval_levels"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_id"], ["users.id"], name="fk_expense_head_limits_created_by_id_users"
        ),
        sa.CheckConstraint(
            "mode IN ('LIMIT', 'ACTUAL', 'POLICY', 'NIL', 'NA')",
            name="ck_expense_head_limits_mode_valid",
        ),
        sa.CheckConstraint(
            "(mode = 'LIMIT') = (limit_amount IS NOT NULL) "
            "AND (limit_amount IS NULL OR limit_amount > 0)",
            name="ck_expense_head_limits_limit_matches_mode",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_expense_head_limits"),
    )
    op.create_index(
        "ix_expense_head_limits_expense_type_id", "expense_head_limits", ["expense_type_id"]
    )
    op.create_index(
        "uq_expense_head_limits_type_level",
        "expense_head_limits",
        ["expense_type_id", "level_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )


def downgrade() -> None:
    op.drop_table("expense_head_limits")
    op.drop_column("expense_types", "sort_order")
    op.drop_column("expense_types", "head_group")
