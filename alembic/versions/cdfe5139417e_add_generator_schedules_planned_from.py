"""add generator_schedules.planned_from

Revision ID: cdfe5139417e
Revises: 70e96f190045
Create Date: 2026-12-12 17:49:40.718847

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "cdfe5139417e"
down_revision: Union[str, None] = "70e96f190045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("generator_schedules", sa.Column("planned_from", sa.DateTime(timezone=True), nullable=True))
    # Every existing row was planned from its first segment's start
    op.execute("UPDATE generator_schedules SET planned_from = (segments -> 0 ->> 'start')::timestamptz")
    op.alter_column("generator_schedules", "planned_from", nullable=False)


def downgrade() -> None:
    op.drop_column("generator_schedules", "planned_from")
