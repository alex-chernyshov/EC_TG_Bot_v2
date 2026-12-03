"""add hours to dtek_schedule_images

Revision ID: 253d69e6e15e
Revises: a1d552a13bc5
Create Date: 2026-12-03 12:21:26.754223

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "253d69e6e15e"
down_revision: Union[str, None] = "a1d552a13bc5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Images are derived data with no record of what they were drawn from; the scheduler re-renders them
    # on its first refresh after restart.
    op.execute("DELETE FROM dtek_schedule_images")
    op.add_column("dtek_schedule_images", sa.Column("hours", postgresql.JSONB(astext_type=sa.Text()), nullable=False))


def downgrade() -> None:
    op.drop_column("dtek_schedule_images", "hours")
