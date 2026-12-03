from sqlalchemy import Column, Date, Integer, LargeBinary, String, UniqueConstraint

from src.db.models.base import Base


class DtekScheduleImage(Base):
    """Pre-rendered schedule PNGs, written by the scheduler in the same transaction as the dtek_schedules rows."""

    __tablename__ = "dtek_schedule_images"
    __table_args__ = (UniqueConstraint("group_code", "day", "lang"),)

    id = Column(Integer, primary_key=True)

    group_code = Column(String, nullable=False)  # e.g. "2.2"
    day = Column(Date, nullable=False)  # Kyiv calendar day
    lang = Column(String, nullable=False)  # BaseLangPack.LANG_CODE
    png = Column(LargeBinary, nullable=False)
    site_updated = Column(String, nullable=False)  # DTEK's own "last updated" text the image shows
