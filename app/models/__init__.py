"""SQLAlchemy models.

Every model must be imported here so that ``Base.metadata`` is complete for
Alembic autogenerate and for ``create_all`` in tests.
"""

from app.models.base import Base
from app.models.editor import PendingSaveMessage
from app.models.lock import EditorLock
from app.models.merge import MergeRequest, MergeStatus
from app.models.repository import (
    DEFAULT_BRANCH_NAME,
    Blob,
    Branch,
    Commit,
    CommitEntry,
    CommitParent,
    Repository,
    RepositoryKind,
)
from app.models.user import Session, User, UserRole, UserStatus

__all__ = [
    "DEFAULT_BRANCH_NAME",
    "Base",
    "Blob",
    "Branch",
    "Commit",
    "CommitEntry",
    "CommitParent",
    "EditorLock",
    "MergeRequest",
    "MergeStatus",
    "PendingSaveMessage",
    "Repository",
    "RepositoryKind",
    "Session",
    "User",
    "UserRole",
    "UserStatus",
]
