"""Three-way merge over the block model.

This is the diff3 algorithm, applied to document blocks instead of text lines.
The **base** (the merge base commit — the last point both branches agreed on) is
used as the anchor: each side is diffed against it, and the two sets of edits are
then replayed together.

Using the base as the anchor is what makes the safety property possible. Diffing
the two branches against *each other* can only say "these differ"; diffing both
against their common ancestor says *who changed what*, which is what
distinguishes "Alice edited this paragraph and Bob did not" (take Alice's) from
"both edited it" (a conflict a human must settle).

Nothing here is auto-resolved when both sides touched the same block. Silently
picking a winner is the single worst thing a system like this can do, because the
loser's work disappears with no trace (§6).
"""

from __future__ import annotations

import difflib
import enum
from dataclasses import dataclass, field

from app.diffing.base import Block, DocumentModel


class Side(enum.StrEnum):
    ours = "ours"
    theirs = "theirs"
    both = "both"
    base = "base"


class BlockAction(enum.StrEnum):
    unchanged = "unchanged"
    modified = "modified"
    deleted = "deleted"


class ConflictKind(enum.StrEnum):
    # Both branches edited the same block to different content.
    both_modified = "both_modified"
    # One branch edited a block the other deleted.
    modified_deleted = "modified_deleted"
    # Both branches inserted different content at the same position.
    both_added = "both_added"


@dataclass
class Conflict:
    """An overlapping edit that a human has to settle."""

    id: str
    kind: ConflictKind
    label: str
    base: str | None
    ours: str | None
    theirs: str | None
    # Filled in during resolution; None while the conflict is outstanding.
    resolution: str | None = None
    resolved_with: Side | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "label": self.label,
            "base": self.base,
            "ours": self.ours,
            "theirs": self.theirs,
            "resolution": self.resolution,
            "resolved_with": self.resolved_with.value if self.resolved_with else None,
        }


@dataclass
class MergedBlock:
    """One block in the merged output."""

    text: str
    label: str
    kind: str
    source: Side
    # Set when this block came out of a conflict, so the applier can be told to
    # wait until it has been resolved.
    conflict_id: str | None = None
    attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class MergeResult:
    blocks: list[MergedBlock]
    conflicts: list[Conflict]
    # Counts describing what the merge actually did, for the summary UI.
    auto_merged: int = 0
    taken_from_ours: int = 0
    taken_from_theirs: int = 0

    @property
    def has_conflicts(self) -> bool:
        return any(c.resolution is None for c in self.conflicts)

    @property
    def unresolved(self) -> list[Conflict]:
        return [c for c in self.conflicts if c.resolution is None]

    def summary(self) -> dict:
        return {
            "blocks": len(self.blocks),
            "auto_merged": self.auto_merged,
            "from_ours": self.taken_from_ours,
            "from_theirs": self.taken_from_theirs,
            "conflicts": len(self.conflicts),
            "unresolved": len(self.unresolved),
        }

    def to_dict(self) -> dict:
        return {
            "summary": self.summary(),
            "has_conflicts": self.has_conflicts,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


# --------------------------------------------------------------- side analysis


@dataclass
class _SideEdits:
    """What one branch did, expressed against base block indices."""

    # base index -> what happened to that block
    actions: dict[int, tuple[BlockAction, Block | None]]
    # base index -> blocks inserted immediately before it (len(base) means "at the end")
    insertions: dict[int, list[Block]]


def _analyse(base: list[Block], side: list[Block]) -> _SideEdits:
    actions: dict[int, tuple[BlockAction, Block | None]] = {}
    insertions: dict[int, list[Block]] = {}

    matcher = difflib.SequenceMatcher(
        None, [b.text for b in base], [b.text for b in side], autojunk=False
    )

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            for offset, block in enumerate(side[j1:j2]):
                actions[i1 + offset] = (BlockAction.unchanged, block)
        elif op == "delete":
            for index in range(i1, i2):
                actions[index] = (BlockAction.deleted, None)
        elif op == "insert":
            insertions.setdefault(i1, []).extend(side[j1:j2])
        else:
            # A replaced region: pair positionally as far as both sides go, then
            # treat the remainder as deletions or insertions.
            replaced = side[j1:j2]
            for offset, index in enumerate(range(i1, i2)):
                if offset < len(replaced):
                    actions[index] = (BlockAction.modified, replaced[offset])
                else:
                    actions[index] = (BlockAction.deleted, None)
            if len(replaced) > (i2 - i1):
                insertions.setdefault(i2, []).extend(replaced[i2 - i1 :])

    return _SideEdits(actions=actions, insertions=insertions)


# ----------------------------------------------------------------- the merge


def merge_models(
    base: DocumentModel, ours: DocumentModel, theirs: DocumentModel
) -> MergeResult:
    """Three-way merge of two branches against their common ancestor."""
    if not (base.file_type is ours.file_type is theirs.file_type):
        raise ValueError("cannot merge documents of different types")

    our_edits = _analyse(base.blocks, ours.blocks)
    their_edits = _analyse(base.blocks, theirs.blocks)

    result = MergeResult(blocks=[], conflicts=[])
    conflict_counter = 0

    def next_conflict_id() -> str:
        nonlocal conflict_counter
        conflict_counter += 1
        return f"c{conflict_counter}"

    for index in range(len(base.blocks) + 1):
        _merge_insertions(
            index,
            our_edits.insertions.get(index, []),
            their_edits.insertions.get(index, []),
            result,
            next_conflict_id,
        )
        if index < len(base.blocks):
            _merge_block(
                base.blocks[index],
                our_edits.actions.get(index, (BlockAction.unchanged, base.blocks[index])),
                their_edits.actions.get(index, (BlockAction.unchanged, base.blocks[index])),
                result,
                next_conflict_id,
            )

    return result


def _merge_insertions(
    position: int,
    ours: list[Block],
    theirs: list[Block],
    result: MergeResult,
    next_conflict_id,  # noqa: ANN001
) -> None:
    if not ours and not theirs:
        return

    if ours and theirs:
        if [b.text for b in ours] == [b.text for b in theirs]:
            # Both branches added the same thing — a common outcome when two
            # people apply the same agreed edit. Adding it twice would be wrong.
            for block in ours:
                result.blocks.append(_merged(block, Side.both))
                result.auto_merged += 1
            return

        conflict_id = next_conflict_id()
        result.conflicts.append(
            Conflict(
                id=conflict_id,
                kind=ConflictKind.both_added,
                label=f"Content inserted by both branches at position {position + 1}",
                base=None,
                ours="\n".join(b.text for b in ours),
                theirs="\n".join(b.text for b in theirs),
            )
        )
        result.blocks.append(
            MergedBlock(
                text="",
                label=f"Insertion at position {position + 1}",
                kind=ours[0].kind,
                source=Side.both,
                conflict_id=conflict_id,
            )
        )
        return

    side = Side.ours if ours else Side.theirs
    for block in ours or theirs:
        result.blocks.append(_merged(block, side))
        if side is Side.ours:
            result.taken_from_ours += 1
        else:
            result.taken_from_theirs += 1


def _merge_block(
    base_block: Block,
    ours: tuple[BlockAction, Block | None],
    theirs: tuple[BlockAction, Block | None],
    result: MergeResult,
    next_conflict_id,  # noqa: ANN001
) -> None:
    our_action, our_block = ours
    their_action, their_block = theirs

    # Neither side touched it.
    if our_action is BlockAction.unchanged and their_action is BlockAction.unchanged:
        result.blocks.append(_merged(our_block or base_block, Side.base))
        return

    # Both deleted it — agreement, not a conflict.
    if our_action is BlockAction.deleted and their_action is BlockAction.deleted:
        result.auto_merged += 1
        return

    # One deleted while the other left it alone: honour the deletion.
    if our_action is BlockAction.deleted and their_action is BlockAction.unchanged:
        result.taken_from_ours += 1
        return
    if their_action is BlockAction.deleted and our_action is BlockAction.unchanged:
        result.taken_from_theirs += 1
        return

    # One edited what the other deleted. There is no safe automatic answer:
    # keeping the edit resurrects deleted content, dropping it discards an edit.
    if BlockAction.deleted in (our_action, their_action):
        ours_deleted = our_action is BlockAction.deleted
        editor = Side.theirs if ours_deleted else Side.ours
        edited = their_block if ours_deleted else our_block
        conflict_id = next_conflict_id()
        result.conflicts.append(
            Conflict(
                id=conflict_id,
                kind=ConflictKind.modified_deleted,
                label=f"{base_block.label} was edited on one branch and deleted on the other",
                base=base_block.text,
                ours=our_block.text if our_action is not BlockAction.deleted else None,
                theirs=their_block.text if their_action is not BlockAction.deleted else None,
            )
        )
        result.blocks.append(
            MergedBlock(
                text=edited.text if edited else base_block.text,
                label=base_block.label,
                kind=base_block.kind,
                source=editor,
                conflict_id=conflict_id,
                attributes=dict(edited.attributes) if edited else {},
            )
        )
        return

    # Only one side edited it: take that edit. This is the case that makes
    # branch-and-merge worth doing, and it must never be reported as a conflict.
    if our_action is BlockAction.unchanged:
        result.blocks.append(_merged(their_block, Side.theirs))
        result.taken_from_theirs += 1
        return
    if their_action is BlockAction.unchanged:
        result.blocks.append(_merged(our_block, Side.ours))
        result.taken_from_ours += 1
        return

    # Both edited it. Identical edits agree; differing edits are a real conflict.
    assert our_block is not None and their_block is not None
    if our_block.text == their_block.text and our_block.attributes == their_block.attributes:
        result.blocks.append(_merged(our_block, Side.both))
        result.auto_merged += 1
        return

    conflict_id = next_conflict_id()
    result.conflicts.append(
        Conflict(
            id=conflict_id,
            kind=ConflictKind.both_modified,
            label=f"{base_block.label} was edited on both branches",
            base=base_block.text,
            ours=our_block.text,
            theirs=their_block.text,
        )
    )
    result.blocks.append(
        MergedBlock(
            text=our_block.text,
            label=base_block.label,
            kind=base_block.kind,
            source=Side.both,
            conflict_id=conflict_id,
            attributes=dict(our_block.attributes),
        )
    )


def _merged(block: Block | None, source: Side) -> MergedBlock:
    assert block is not None
    return MergedBlock(
        text=block.text,
        label=block.label,
        kind=block.kind,
        source=source,
        attributes=dict(block.attributes),
    )


# ------------------------------------------------------------------ resolution


def apply_resolutions(result: MergeResult, resolutions: dict[str, dict]) -> MergeResult:
    """Settle conflicts with the user's choices.

    Each entry is ``{"choice": "ours"|"theirs"|"base"|"manual", "text": ...}``.
    ``manual`` is what lets someone type a combined sentence rather than being
    forced to discard one side wholesale.
    """
    by_id = {c.id: c for c in result.conflicts}

    for conflict_id, choice in resolutions.items():
        conflict = by_id.get(conflict_id)
        if conflict is None:
            raise KeyError(f"unknown conflict {conflict_id!r}")

        selection = choice.get("choice", "manual")
        if selection == "manual":
            text = choice.get("text")
            if text is None:
                raise ValueError(f"conflict {conflict_id!r} needs 'text' for a manual resolution")
            conflict.resolution = text
            conflict.resolved_with = None
        else:
            try:
                side = Side(selection)
            except ValueError as exc:
                raise ValueError(f"invalid resolution choice {selection!r}") from exc
            # Choosing a side that deleted the block resolves to empty, which the
            # applier drops — that is how "accept the deletion" is expressed.
            conflict.resolution = {
                Side.ours: conflict.ours,
                Side.theirs: conflict.theirs,
                Side.base: conflict.base,
            }[side] or ""
            conflict.resolved_with = side

    for block in result.blocks:
        conflict = by_id.get(block.conflict_id) if block.conflict_id else None
        if conflict is not None and conflict.resolution is not None:
            block.text = conflict.resolution

    return result


def resolved_blocks(result: MergeResult) -> list[MergedBlock]:
    """The final block sequence, once every conflict has an answer."""
    if result.has_conflicts:
        raise ValueError("cannot produce merged content while conflicts are unresolved")
    return [b for b in result.blocks if b.text.strip()]
