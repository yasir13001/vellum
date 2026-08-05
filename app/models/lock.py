"""Editor locks held by the document server.

WOPI hosts are required to implement locking: the editor takes a lock when it
opens a document and releases it on close, so a second editor cannot start from
a version that is about to be overwritten. Locks are opaque strings chosen by
the client — the host stores and compares them, and never interprets them.

They expire (30 minutes by the spec, refreshed while an editor stays open) so a
browser that dies does not leave a document locked forever.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDMixin


class EditorLock(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "editor_locks"
    __table_args__ = (
        UniqueConstraint("repository_id", "branch", name="uq_editor_locks_repo_branch"),
    )

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    branch: Mapped[str] = mapped_column(String(128), nullable=False)
    # Opaque to us; generated and matched by the document server.
    lock_value: Mapped[str] = mapped_column(String(1024), nullable=False)
    held_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    held_by = relationship("User", lazy="selectin")

    @property
    def is_expired(self) -> bool:
        moment = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=UTC)
        return moment <= datetime.now(UTC)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<EditorLock {self.branch} {'expired' if self.is_expired else 'held'}>"
