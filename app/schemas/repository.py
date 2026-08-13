"""Request/response models for repositories, branches and commits."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.repository import RepositoryKind
from app.storage.filetypes import FileType


class AuthorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    display_name: str | None


class CommitOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    message: str
    # Null for a folder, which has no single content of its own — its bytes live
    # in the tree, one hash per file.
    content_hash: str | None
    size: int
    is_merge: bool
    parent_ids: list[uuid.UUID]
    author: AuthorOut
    created_at: datetime
    diff_summary: dict | None = None

    @classmethod
    def from_commit(cls, commit) -> CommitOut:  # noqa: ANN001 - ORM model
        return cls(
            id=commit.id,
            repository_id=commit.repository_id,
            message=commit.message,
            content_hash=commit.content_hash,
            # A folder's size is the sum of its files, so the number means the
            # same thing for both kinds: how much this version weighs.
            size=(
                commit.blob.size
                if commit.blob
                else sum(entry.blob.size for entry in commit.entries if entry.blob)
            ),
            is_merge=commit.is_merge,
            parent_ids=commit.parent_ids,
            author=AuthorOut.model_validate(commit.author),
            created_at=commit.created_at,
            diff_summary=commit.diff_json,
        )


class CommitFileOut(BaseModel):
    """One file inside a commit's tree."""

    model_config = ConfigDict(from_attributes=True)

    path: str
    file_type: str
    content_hash: str
    size: int


class CommitDetailOut(CommitOut):
    """A single commit, including the files it contains.

    Separate from CommitOut because history listings return up to a hundred
    commits, and attaching every file to each of them would turn a log into a
    payload measured in thousands of rows.
    """

    files: list[CommitFileOut] = []

    @classmethod
    def from_commit(cls, commit) -> CommitDetailOut:  # noqa: ANN001 - ORM model
        base = CommitOut.from_commit(commit)
        return cls(
            **base.model_dump(),
            files=[
                CommitFileOut(
                    path=entry.path,
                    file_type=entry.file_type.value,
                    content_hash=entry.content_hash,
                    size=entry.blob.size if entry.blob else 0,
                )
                for entry in sorted(commit.entries, key=lambda e: e.path.lower())
            ],
        )


class BranchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    name: str
    head_commit_id: uuid.UUID
    is_default: bool
    created_by: AuthorOut
    created_at: datetime
    merged_at: datetime | None

    @classmethod
    def from_branch(cls, branch, *, default_branch: str) -> BranchOut:  # noqa: ANN001 - ORM model
        return cls(
            id=branch.id,
            repository_id=branch.repository_id,
            name=branch.name,
            head_commit_id=branch.head_commit_id,
            is_default=branch.name == default_branch,
            created_by=AuthorOut.model_validate(branch.created_by),
            created_at=branch.created_at,
            merged_at=branch.merged_at,
        )


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    kind: RepositoryKind
    # Null for a folder, which holds whatever mix of formats it was given.
    file_type: FileType | None
    default_branch: str
    owner: AuthorOut
    created_at: datetime


class RepositoryDetailOut(RepositoryOut):
    branches: list[BranchOut]
    commit_count: int


class CreateBranchRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    from_branch: str | None = None
    from_commit_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _only_one_start_point(self) -> CreateBranchRequest:
        if self.from_branch and self.from_commit_id:
            raise ValueError("specify either from_branch or from_commit_id, not both")
        return self


class CommitResponse(BaseModel):
    commit: CommitOut
    branch: BranchOut
    # False when the upload was byte-identical to the branch head, so no new
    # commit was created.
    created: bool
    message: str


class CreateRepositoryResponse(BaseModel):
    repository: RepositoryOut
    branch: BranchOut
    commit: CommitOut
