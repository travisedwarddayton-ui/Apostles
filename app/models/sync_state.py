import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class SyncState(Base):
    __tablename__ = "sync_states"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id"), unique=True
    )

    # Cursors for incremental sync
    email_delta_link: Mapped[str | None] = mapped_column(String(2048))
    calendar_delta_link: Mapped[str | None] = mapped_column(String(2048))

    last_email_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_calendar_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    status: Mapped[str] = mapped_column(String(50), default="pending")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    student: Mapped["Student"] = relationship(back_populates="sync_state")

    def __repr__(self):
        return f"<SyncState student={self.student_id} status={self.status}>"
