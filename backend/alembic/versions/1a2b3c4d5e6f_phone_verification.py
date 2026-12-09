"""persist phone verification and OTP purpose"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "1a2b3c4d5e6f"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "phone_verified",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )

    with op.batch_alter_table("otp_records", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "purpose",
                sa.String(length=20),
                server_default=sa.text("'login'"),
                nullable=False,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("otp_records", schema=None) as batch_op:
        batch_op.drop_column("purpose")

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("phone_verified")
