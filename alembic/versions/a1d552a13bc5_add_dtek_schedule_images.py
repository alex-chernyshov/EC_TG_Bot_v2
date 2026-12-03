"""add dtek_schedule_images

Revision ID: a1d552a13bc5
Revises: a1c3d5e7f901
Create Date: 2026-12-03 10:58:35.612521

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a1d552a13bc5"
down_revision: Union[str, None] = "a1c3d5e7f901"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dtek_schedule_images",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("group_code", sa.String(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("lang", sa.String(), nullable=False),
        sa.Column("png", sa.LargeBinary(), nullable=False),
        sa.Column("site_updated", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_code", "day", "lang"),
    )


def downgrade() -> None:
    op.drop_table("dtek_schedule_images")
