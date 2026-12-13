from sqlalchemy import Column, DateTime, ForeignKey, Integer, func
from sqlalchemy.dialects.postgresql import JSONB

from src.db.models.base import Base


class GeneratorSchedule(Base):
    """Generator plan for one outage (src/generator_schedule.py). One row per build; the latest row wins."""

    __tablename__ = "generator_schedules"
    __mapper_args__ = {"eager_defaults": True}

    id = Column(Integer, primary_key=True)

    outage_status_id = Column(Integer, ForeignKey("statuses.id"), nullable=False, index=True)  # the POWER→OFF row
    built_at = Column(DateTime(timezone=True), server_default=func.now())
    # The start this plan was built from; DTEK refreshes recompute ⚡ from it to see whether ⚡ moved
    planned_from = Column(DateTime(timezone=True), nullable=False)
    expected_power_on = Column(DateTime(timezone=True), nullable=True)  # DTEK's ⚡ time, where the ⚡ line is
    segments = Column(JSONB, nullable=False)  # segments_to_json(...)
