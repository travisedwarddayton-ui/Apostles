import uuid

from sqlalchemy import String, Enum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class University(Base):
    __tablename__ = "universities"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255))
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    provider: Mapped[str] = mapped_column(
        Enum("microsoft", "google", name="email_provider"),
    )

    students: Mapped[list["Student"]] = relationship(back_populates="university")

    def __repr__(self):
        return f"<University {self.name} ({self.domain})>"
