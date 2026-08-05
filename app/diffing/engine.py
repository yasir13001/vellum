"""Comparing two document models.

Two matching strategies, because the formats differ in what identifies a block:

* **Sequence** — for prose, where a block's identity is its position in a run of
  text. Inserting a paragraph must not make every later paragraph look rewritten,
  so blocks are aligned with :class:`difflib.SequenceMatcher` on their text.
* **Keyed** — for grids, where a block has a stable name of its own (``Sheet1!B7``).
  Matching by key is both correct and cheaper.
"""

from __future__ import annotations

import difflib
import enum

from app.diffing.base import (
    MAX_REPORTED_CHANGES,
    Block,
    Change,
    ChangeType,
    DiffResult,
    DocumentModel,
    similarity,
    word_diff,
)

# Below this, two blocks in a replaced region are treated as an unrelated
# delete + insert rather than as one paragraph having been edited. Chosen so a
# reworded sentence still pairs up, but a paragraph replaced wholesale does not
# produce a meaningless word diff against unrelated text.
REWRITE_THRESHOLD = 0.4


class MatchStrategy(enum.StrEnum):
    sequence = "sequence"
    keyed = "keyed"


def diff_models(
    base: DocumentModel,
    other: DocumentModel,
    *,
    strategy: MatchStrategy = MatchStrategy.sequence,
    max_changes: int = MAX_REPORTED_CHANGES,
) -> DiffResult:
    if base.file_type is not other.file_type:
        raise ValueError("cannot diff documents of different types")

    changes, unchanged = (
        _diff_keyed(base, other)
        if strategy is MatchStrategy.keyed
        else _diff_sequence(base, other)
    )

    result = DiffResult(
        file_type=base.file_type,
        changes=changes[:max_changes],
        unchanged=unchanged,
        total_changes=len(changes),
        truncated=len(changes) > max_changes,
        property_changes=_property_changes(base, other),
    )
    for change in changes:
        if change.change_type is ChangeType.added:
            result.added += 1
        elif change.change_type is ChangeType.removed:
            result.removed += 1
        else:
            result.modified += 1
    return result


def _property_changes(base: DocumentModel, other: DocumentModel) -> dict[str, list]:
    changes: dict[str, list] = {}
    for name in sorted(set(base.properties) | set(other.properties)):
        before, after = base.properties.get(name), other.properties.get(name)
        if before != after:
            changes[name] = [before, after]
    return changes


# ------------------------------------------------------------ keyed comparison


def _diff_keyed(base: DocumentModel, other: DocumentModel) -> tuple[list[Change], int]:
    before_blocks, after_blocks = base.by_key(), other.by_key()
    changes: list[Change] = []
    unchanged = 0

    for key in sorted(set(before_blocks) | set(after_blocks)):
        before, after = before_blocks.get(key), after_blocks.get(key)
        if before is None:
            changes.append(_added(after))
        elif after is None:
            changes.append(_removed(before))
        elif _differs(before, after):
            changes.append(_modified(before, after))
        else:
            unchanged += 1

    return changes, unchanged


# --------------------------------------------------------- sequence comparison


def _diff_sequence(base: DocumentModel, other: DocumentModel) -> tuple[list[Change], int]:
    before_blocks, after_blocks = base.blocks, other.blocks
    matcher = difflib.SequenceMatcher(
        None, [b.text for b in before_blocks], [b.text for b in after_blocks], autojunk=False
    )

    changes: list[Change] = []
    unchanged = 0

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            # Text matched, but the styling may not have: a paragraph promoted to
            # a heading is a real change even though its words are identical.
            for before, after in zip(before_blocks[i1:i2], after_blocks[j1:j2], strict=True):
                if before.attributes != after.attributes:
                    changes.append(_modified(before, after))
                else:
                    unchanged += 1
        elif op == "delete":
            changes.extend(_removed(b) for b in before_blocks[i1:i2])
        elif op == "insert":
            changes.extend(_added(b) for b in after_blocks[j1:j2])
        else:
            changes.extend(_diff_replaced(before_blocks[i1:i2], after_blocks[j1:j2]))

    return changes, unchanged


def _diff_replaced(before: list[Block], after: list[Block]) -> list[Change]:
    """Resolve a replaced region into edits, deletions and insertions.

    ``difflib`` reports a whole region as replaced without saying which old block
    became which new one. Pairing them up by similarity is what turns "10 lines
    changed" into "this sentence was reworded".
    """
    changes: list[Change] = []
    remaining_after = list(enumerate(after))

    for old in before:
        best_index: int | None = None
        best_score = REWRITE_THRESHOLD

        for position, (_, candidate) in enumerate(remaining_after):
            score = similarity(old.text, candidate.text)
            if score > best_score:
                best_index, best_score = position, score

        if best_index is None:
            changes.append(_removed(old))
        else:
            _, new = remaining_after.pop(best_index)
            changes.append(_modified(old, new))

    changes.extend(_added(block) for _, block in remaining_after)
    return changes


# ------------------------------------------------------------- change builders


def _differs(before: Block, after: Block) -> bool:
    return before.text != after.text or before.attributes != after.attributes


def _added(block: Block) -> Change:
    return Change(
        change_type=ChangeType.added,
        key=block.key,
        label=block.label,
        kind=block.kind,
        after=block.text,
    )


def _removed(block: Block) -> Change:
    return Change(
        change_type=ChangeType.removed,
        key=block.key,
        label=block.label,
        kind=block.kind,
        before=block.text,
    )


def _modified(before: Block, after: Block) -> Change:
    attribute_changes: dict[str, list[str | None]] = {}
    for name in sorted(set(before.attributes) | set(after.attributes)):
        old, new = before.attributes.get(name), after.attributes.get(name)
        if old != new:
            attribute_changes[name] = [old, new]

    return Change(
        change_type=ChangeType.modified,
        key=after.key,
        # The new location is what a reader will look at.
        label=after.label,
        kind=after.kind,
        before=before.text,
        after=after.text,
        word_diff=word_diff(before.text, after.text) if before.text != after.text else None,
        attribute_changes=attribute_changes,
    )
