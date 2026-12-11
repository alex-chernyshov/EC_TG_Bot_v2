"""add generator_schedules

Revision ID: 70e96f190045
Revises: 80dd1b92b84d
Create Date: 2026-12-11 14:48:19.552885

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "70e96f190045"
down_revision: Union[str, None] = "80dd1b92b84d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "generator_schedules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("outage_status_id", sa.Integer(), nullable=False),
        sa.Column("built_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.Column("expected_power_on", sa.DateTime(timezone=True), nullable=True),
        sa.Column("segments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(["outage_status_id"], ["statuses.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_generator_schedules_outage_status_id"), "generator_schedules", ["outage_status_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_generator_schedules_outage_status_id"), table_name="generator_schedules")
    op.drop_table("generator_schedules")
