"""Merge requests and their conflict state.

A merge that hits conflicts cannot complete in one request — a human has to
settle each one, possibly over minutes or days. The analysis is therefore
persisted rather than recomputed, so the resolution UI works against a stable
snapshot and two people cannot resolve subtly different versions of the same
merge.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONColumn, TimestampMixin, UUIDMixin


class MergeStatus(enum.StrEnum):
    clean = "clean"  # analysed, no conflicts, ready to complete
    conflicted = "conflicted"  # waiting on human resolution
    merged = "merged"  # completed; merge_commit_id is set
    abandoned = "abandoned"


class MergeRequest(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "merge_requests"

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Branch names are recorded alongside the ids so a completed merge still
    # reads correctly after a branch has been deleted.
    source_branch: Mapped[str] = mapped_column(String(128), nullable=False)
    target_branch: Mapped[str] = mapped_column(String(128), nullable=False)

    # The three commits the analysis was computed from. Pinning them is what lets
    # the merge detect that a branch moved on while conflicts were being resolved.
    base_commit_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commits.id", ondelete="RESTRICT")
    )
    source_commit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commits.id", ondelete="RESTRICT"), nullable=False
    )
    target_commit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commits.id", ondelete="RESTRICT"), nullable=False
    )

    status: Mapped[MergeStatus] = mapped_column(
        Enum(MergeStatus, native_enum=False, length=16), nullable=False
    )
    # The serialized MergeResult: summary plus every conflict and its resolution.
    conflict_data: Mapped[dict | None] = mapped_column(JSONColumn)
    summary: Mapped[str | None] = mapped_column(Text)

    merge_commit_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commits.id", ondelete="RESTRICT")
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by = relationship("User", foreign_keys=[created_by_id], lazy="selectin")
    resolved_by = relationship("User", foreign_keys=[resolved_by_id], lazy="selectin")

    @property
    def is_open(self) -> bool:
        return self.status in (MergeStatus.clean, MergeStatus.conflicted)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<MergeRequest {self.source_branch}->{self.target_branch} {self.status.value}>"
