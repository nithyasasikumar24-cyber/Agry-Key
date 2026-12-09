"""Prevent reuse of a settled order for platform-verified sales.

Revision ID: a8f3c1d9e2b4
Revises: e4f5a6b7c8d9
Create Date: 2026-12-09 16:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a8f3c1d9e2b4"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "platform_verified_sale_claims",
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("payment_id", sa.Integer(), nullable=False),
        sa.Column("produce_batch_id", sa.String(length=50), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"]),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"]),
        sa.ForeignKeyConstraint(
            ["produce_batch_id"],
            ["verified_produce_stock.produce_batch_id"],
        ),
        sa.PrimaryKeyConstraint("order_id"),
        sa.UniqueConstraint("payment_id", name="uq_platform_verified_sale_payment_id"),
    )


def downgrade() -> None:
    op.drop_table("platform_verified_sale_claims")
