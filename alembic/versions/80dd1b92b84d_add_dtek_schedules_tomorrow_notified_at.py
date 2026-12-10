"""add dtek_schedules tomorrow_notified_at

Revision ID: 80dd1b92b84d
Revises: 3fa237529731
Create Date: 2026-12-10 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "80dd1b92b84d"
down_revision: Union[str, None] = "3fa237529731"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("dtek_schedules", sa.Column("tomorrow_notified_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("dtek_schedules", "tomorrow_notified_at")
