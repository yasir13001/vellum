"""A commit message waiting to be attached to the editor's next save.

The editor saves through WOPI, which carries no room for a message of our own —
Collabora sends bytes and nothing else. So when someone types a message and hits
Save, the message is parked here first and the PutFile handler picks it up.

Scoped per user as well as per branch: two people editing different branches of
the same document must not steal each other's message.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class PendingSaveMessage(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "pending_save_messages"
    __table_args__ = (
        UniqueConstraint(
            "repository_id", "branch", "user_id", name="uq_pending_save_message"
        ),
    )

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    branch: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<PendingSaveMessage {self.branch} {self.message[:24]!r}>"
