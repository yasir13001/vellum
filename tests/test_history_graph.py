"""Unit tests for the history DAG: ancestry, merge base, first-parent order.

These are the primitives the three-way merge in M4 is built on — picking the
wrong merge base silently produces a wrong merge, so they are tested directly
against hand-built graphs rather than only through the API.
"""

from __future__ import annotations

import hashlib
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.repository import Blob, Commit, CommitParent, Repository
from app.models.user import User, UserRole, UserStatus
from app.services import repositories as repo_service
from app.storage.filetypes import FileType


@pytest.fixture
async def author(db: AsyncSession) -> User:
    user = User(
        username="grapher",
        email="grapher@lan.local",
        password_hash="x",
        role=UserRole.admin,
        status=UserStatus.active,
    )
    db.add(user)
    await db.flush()
    return user


@pytest.fixture
async def repository(db: AsyncSession, author: User) -> Repository:
    repo = Repository(name="Graph", file_type=FileType.docx, owner_id=author.id)
    db.add(repo)
    await db.flush()
    return repo


class GraphBuilder:
    """Builds labelled commit graphs directly in the database.

    Each commit gets its own `blobs` row, since `commits.content_hash` is a real
    foreign key. Only the metadata row is created — these tests are about graph
    shape, so nothing is written to disk.
    """

    def __init__(self, db: AsyncSession, repository: Repository, author: User) -> None:
        self.db = db
        self.repository = repository
        self.author = author
        self.by_label: dict[str, Commit] = {}

    async def add(self, label: str, *parents: str) -> Commit:
        content_hash = hashlib.sha256(f"{self.repository.id}:{label}".encode()).hexdigest()
        self.db.add(
            Blob(
                content_hash=content_hash,
                storage_path=f"{content_hash[:2]}/{content_hash[2:4]}/{content_hash}",
                size=len(label),
            )
        )
        await self.db.flush()

        commit = Commit(
            repository_id=self.repository.id,
            author_id=self.author.id,
            message=label,
            content_hash=content_hash,
            is_merge=len(parents) > 1,
        )
        self.db.add(commit)
        await self.db.flush()
        for position, parent_label in enumerate(parents):
            self.db.add(
                CommitParent(
                    commit_id=commit.id,
                    parent_id=self.by_label[parent_label].id,
                    position=position,
                )
            )
        await self.db.flush()
        self.by_label[label] = commit
        return commit

    def id(self, label: str) -> uuid.UUID:
        return self.by_label[label].id


@pytest.fixture
async def graph(db: AsyncSession, repository: Repository, author: User) -> GraphBuilder:
    return GraphBuilder(db, repository, author)


async def test_ancestry_of_a_linear_history(graph: GraphBuilder, db: AsyncSession) -> None:
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("C", "B")

    distances = await repo_service.ancestry(db, graph.id("C"))

    assert distances[graph.id("C")] == 0
    assert distances[graph.id("B")] == 1
    assert distances[graph.id("A")] == 2


async def test_merge_base_of_two_diverged_branches(graph: GraphBuilder, db: AsyncSession) -> None:
    #   A ── B ── D   (main)
    #     └── C ── E  (feature)
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("D", "B")
    await graph.add("C", "A")
    await graph.add("E", "C")

    base = await repo_service.find_merge_base(db, graph.id("D"), graph.id("E"))

    assert base == graph.id("A")


async def test_merge_base_picks_the_closest_common_ancestor(
    graph: GraphBuilder, db: AsyncSession
) -> None:
    """With nested branch points, the older shared ancestor must not win."""
    #   A ── B ── C ── D  (main)
    #             └── E   (feature, branched from C not A)
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("C", "B")
    await graph.add("D", "C")
    await graph.add("E", "C")

    base = await repo_service.find_merge_base(db, graph.id("D"), graph.id("E"))

    assert base == graph.id("C")


async def test_merge_base_of_a_commit_with_itself_is_itself(
    graph: GraphBuilder, db: AsyncSession
) -> None:
    await graph.add("A")

    assert await repo_service.find_merge_base(db, graph.id("A"), graph.id("A")) == graph.id("A")


async def test_merge_base_when_one_branch_contains_the_other(
    graph: GraphBuilder, db: AsyncSession
) -> None:
    """A fast-forward case: the base is the older commit itself."""
    await graph.add("A")
    await graph.add("B", "A")

    base = await repo_service.find_merge_base(db, graph.id("A"), graph.id("B"))

    assert base == graph.id("A")


async def test_unrelated_histories_have_no_merge_base(
    graph: GraphBuilder, db: AsyncSession
) -> None:
    await graph.add("A")
    await graph.add("X")

    assert await repo_service.find_merge_base(db, graph.id("A"), graph.id("X")) is None


async def test_is_ancestor(graph: GraphBuilder, db: AsyncSession) -> None:
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("C", "A")

    assert await repo_service.is_ancestor(
        db, ancestor_id=graph.id("A"), descendant_id=graph.id("B")
    )
    assert not await repo_service.is_ancestor(
        db, ancestor_id=graph.id("B"), descendant_id=graph.id("C")
    )


async def test_history_walk_includes_both_sides_of_a_merge(
    graph: GraphBuilder, db: AsyncSession, repository: Repository
) -> None:
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("C", "A")
    merge = await graph.add("M", "B", "C")

    history = await repo_service.commit_history(
        db, repository_id=repository.id, head_commit_id=merge.id
    )

    assert {c.message for c in history} == {"M", "B", "C", "A"}


async def test_first_parent_is_the_branch_merged_into(
    graph: GraphBuilder, db: AsyncSession
) -> None:
    """Parent order is what makes 'which branch was this merged into' answerable."""
    await graph.add("A")
    await graph.add("B", "A")
    await graph.add("C", "A")
    merge = await graph.add("M", "B", "C")
    # The edges were inserted after this object was created, so load them the
    # way a request would.
    await db.refresh(merge, ["parent_links"])

    assert merge.is_merge is True
    assert merge.parent_ids == [graph.id("B"), graph.id("C")]
    assert merge.first_parent_id == graph.id("B")


async def test_history_respects_the_limit(
    graph: GraphBuilder, db: AsyncSession, repository: Repository
) -> None:
    await graph.add("c0")
    for index in range(1, 10):
        await graph.add(f"c{index}", f"c{index - 1}")

    history = await repo_service.commit_history(
        db, repository_id=repository.id, head_commit_id=graph.id("c9"), limit=3
    )

    assert len(history) == 3
