from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UserSubscription(Base):
    __tablename__ = "user_subscriptions"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    plan: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="free",
        comment="Values: free, premium",
    )
    premium_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    premium_period_ends_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    free_period_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    free_form_checks_used: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    free_agent_answers_used: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    tour_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="pending",
        comment="Values: pending, completed, dismissed",
    )
    tour_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class FormCheckUsageEvent(Base):
    __tablename__ = "form_check_usage_events"
    __table_args__ = (UniqueConstraint("user_id", "attempt_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    attempt_id: Mapped[str] = mapped_column(String(64), nullable=False)
    counted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
