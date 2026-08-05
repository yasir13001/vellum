"""Request/response models for the merge workflow."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.merge import MergeStatus
from app.schemas.repository import AuthorOut


class StartMergeRequest(BaseModel):
    source: str = Field(description="Branch to merge from")
    target: str = Field(description="Branch to merge into")


class ConflictOut(BaseModel):
    id: str
    kind: str
    label: str
    base: str | None
    ours: str | None
    theirs: str | None
    resolution: str | None
    resolved_with: str | None


class MergeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    source_branch: str
    target_branch: str
    status: MergeStatus
    summary: str | None
    base_commit_id: uuid.UUID | None
    source_commit_id: uuid.UUID
    target_commit_id: uuid.UUID
    merge_commit_id: uuid.UUID | None
    created_by: AuthorOut
    created_at: datetime
    resolved_at: datetime | None
    conflicts: list[ConflictOut] = []
    fast_forward: bool = False

    @classmethod
    def from_model(cls, merge) -> MergeOut:  # noqa: ANN001 - ORM model
        data = merge.conflict_data or {}
        return cls(
            id=merge.id,
            repository_id=merge.repository_id,
            source_branch=merge.source_branch,
            target_branch=merge.target_branch,
            status=merge.status,
            summary=merge.summary,
            base_commit_id=merge.base_commit_id,
            source_commit_id=merge.source_commit_id,
            target_commit_id=merge.target_commit_id,
            merge_commit_id=merge.merge_commit_id,
            created_by=AuthorOut.model_validate(merge.created_by),
            created_at=merge.created_at,
            resolved_at=merge.resolved_at,
            conflicts=[ConflictOut(**c) for c in data.get("conflicts", [])],
            fast_forward=bool(data.get("fast_forward")),
        )


class ConflictResolution(BaseModel):
    """One user decision about one conflict.

    ``manual`` exists so a reviewer can write a combined sentence instead of
    being forced to throw away one side's work.
    """

    choice: Literal["ours", "theirs", "base", "manual"]
    text: str | None = None

    @model_validator(mode="after")
    def _manual_needs_text(self) -> ConflictResolution:
        if self.choice == "manual" and self.text is None:
            raise ValueError("a manual resolution requires 'text'")
        return self


class ResolveRequest(BaseModel):
    # Conflict id -> the decision made about it.
    resolutions: dict[str, ConflictResolution]


class CompleteMergeRequest(BaseModel):
    message: str | None = None


class CompleteMergeResponse(BaseModel):
    merge: MergeOut
    # None for a fast-forward, which records no new commit.
    merge_commit_id: uuid.UUID | None
    target_branch_head: uuid.UUID
    message: str
