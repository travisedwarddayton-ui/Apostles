import uuid
from datetime import datetime

from sqlalchemy import String, ForeignKey, Text, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Student(Base):
    __tablename__ = "students"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    university_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("universities.id"))

    # OAuth tokens (encrypted at rest in production)
    access_token: Mapped[str | None] = mapped_column(Text)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    university: Mapped["University"] = relationship(back_populates="students")
    sync_state: Mapped["SyncState | None"] = relationship(back_populates="student")

    def __repr__(self):
        return f"<Student {self.email}>"
