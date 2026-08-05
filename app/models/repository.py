"""The git-like object model: repositories, branches, commits and blobs.

A **repository** is one logical document (``Q3_Report.docx``) that owns a history
graph. A **commit** is an immutable snapshot pointing at a **blob**; a **branch**
is a movable pointer to a commit. Commits carry their parents through an
association table rather than a single column, because a merge commit has two.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONColumn, TimestampMixin, UUIDMixin
from app.storage.filetypes import FileType

DEFAULT_BRANCH_NAME = "main"


class Blob(TimestampMixin, Base):
    """Metadata for one stored file version.

    The primary key *is* the content hash, so identical document versions
    collapse to a single row and a single file on disk no matter how many
    commits or repositories reference them.
    """

    __tablename__ = "blobs"

    content_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Relative to the configured storage root, so the whole store stays portable
    # between machines and between Windows and Linux paths.
    storage_path: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Blob {self.content_hash[:12]} {self.size}B>"


class Repository(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "repositories"
    __table_args__ = (UniqueConstraint("name", name="uq_repositories_name"),)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    file_type: Mapped[FileType] = mapped_column(
        Enum(FileType, native_enum=False, length=8), nullable=False
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    # A name rather than an FK to `branches`, which would make repositories and
    # branches mutually dependent and force a deferred-constraint dance on insert.
    default_branch: Mapped[str] = mapped_column(
        String(128), default=DEFAULT_BRANCH_NAME, nullable=False
    )

    owner = relationship("User", lazy="selectin")
    branches: Mapped[list[Branch]] = relationship(
        back_populates="repository", cascade="all, delete-orphan", lazy="selectin"
    )
    commits: Mapped[list[Commit]] = relationship(
        back_populates="repository", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Repository {self.name}>"


class Commit(UUIDMixin, TimestampMixin, Base):
    """An immutable snapshot of the document.

    Nothing here is ever updated after insert — history is append-only, which is
    what makes concurrent commits safe to reason about.
    """

    __tablename__ = "commits"
    __table_args__ = (Index("ix_commits_repo_created", "repository_id", "created_at"),)

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    author_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(
        ForeignKey("blobs.content_hash", ondelete="RESTRICT"), nullable=False
    )
    # Structured diff against the first parent, filled in by the format-specific
    # diff engine (M3). Null on a root commit, which has nothing to compare to.
    diff_json: Mapped[dict | None] = mapped_column(JSONColumn)
    # Denormalised so `git log` style listings don't need to join the parents table.
    is_merge: Mapped[bool] = mapped_column(default=False, nullable=False)

    repository: Mapped[Repository] = relationship(back_populates="commits")
    author = relationship("User", lazy="selectin")
    blob: Mapped[Blob] = relationship(lazy="selectin")

    parent_links: Mapped[list[CommitParent]] = relationship(
        back_populates="child",
        foreign_keys="CommitParent.commit_id",
        cascade="all, delete-orphan",
        order_by="CommitParent.position",
        lazy="selectin",
    )

    @property
    def parent_ids(self) -> list[uuid.UUID]:
        return [link.parent_id for link in self.parent_links]

    @property
    def first_parent_id(self) -> uuid.UUID | None:
        """The branch a merge was made *into* — the mainline, as in `git log --first-parent`."""
        return self.parent_links[0].parent_id if self.parent_links else None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Commit {str(self.id)[:8]} {self.message[:32]!r}>"


class CommitParent(Base):
    """Edge in the history DAG.

    ``position`` preserves parent order: 0 is the branch merged into, 1 is the
    branch merged from. That ordering is what makes first-parent history and
    three-way merge base lookup well defined.
    """

    __tablename__ = "commit_parents"
    __table_args__ = (
        UniqueConstraint("commit_id", "position", name="uq_commit_parents_position"),
        Index("ix_commit_parents_parent", "parent_id"),
    )

    commit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commits.id", ondelete="CASCADE"), primary_key=True
    )
    parent_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commits.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    child: Mapped[Commit] = relationship(back_populates="parent_links", foreign_keys=[commit_id])


class Branch(UUIDMixin, TimestampMixin, Base):
    """A named, movable pointer to a commit."""

    __tablename__ = "branches"
    __table_args__ = (
        UniqueConstraint("repository_id", "name", name="uq_branches_repo_name"),
    )

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    head_commit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commits.id", ondelete="RESTRICT"), nullable=False
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # Set when a branch has been merged back, so the UI can hide stale branches
    # without destroying the history that points at them.
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    repository: Mapped[Repository] = relationship(back_populates="branches")
    head_commit: Mapped[Commit] = relationship(lazy="selectin")
    created_by = relationship("User", lazy="selectin")

    @property
    def is_default(self) -> bool:
        return self.name == self.repository.default_branch

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Branch {self.name} -> {str(self.head_commit_id)[:8]}>"
