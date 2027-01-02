from sqlalchemy import Column, DateTime, Integer

from src.db.models.base import Base


class DtekFetchStatus(Base):
    """Single row (id = 1): when the scheduler last read the DTEK mirrors successfully, changed data or not."""

    __tablename__ = "dtek_fetch_status"

    id = Column(Integer, primary_key=True)
    last_success_at = Column(DateTime(timezone=True), nullable=False)
