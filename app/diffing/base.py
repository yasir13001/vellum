"""Format-agnostic document model and diff types.

Office files are ZIP archives of XML, so a byte diff of two versions is noise —
resaving a document with no edits changes compression and part ordering. Every
format is therefore reduced to an ordered list of :class:`Block`s (a paragraph, a
spreadsheet cell, a slide's text) and diffed at that level, which is what makes
the output mean something to a human (§3.3).

The same block model is what the three-way merge in M4 operates on, so adding a
format means writing one extractor, not a second diff and merge implementation.
"""

from __future__ import annotations

import difflib
import enum
import re
from dataclasses import asdict, dataclass, field
from typing import Protocol

from app.storage.filetypes import FileType


class ChangeType(enum.StrEnum):
    added = "added"
    removed = "removed"
    modified = "modified"
    moved = "moved"


@dataclass(frozen=True)
class Block:
    """One addressable unit of document content.

    ``key`` is the identity used for matching across versions. For a paragraph
    that is its position, so a paragraph edited in place reads as *modified*
    rather than as a delete plus an insert; for a spreadsheet cell it is the
    cell reference, which is stable regardless of what happened around it.
    """

    key: str
    text: str
    # Human-readable location shown in the UI: "Paragraph 4", "Sheet1!B7".
    label: str
    kind: str = "paragraph"
    # Formatting/context the diff should report but not treat as identity,
    # e.g. a paragraph's style name or a cell's formula.
    attributes: dict[str, str] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.text.strip()


@dataclass
class DocumentModel:
    """The comparable content of one document version."""

    file_type: FileType
    blocks: list[Block]
    # Format-level facts worth surfacing that are not block content: page count,
    # sheet names, slide count.
    properties: dict[str, str | int] = field(default_factory=dict)

    def by_key(self) -> dict[str, Block]:
        return {block.key: block for block in self.blocks}

    @property
    def text(self) -> str:
        return "\n".join(block.text for block in self.blocks)


@dataclass
class Change:
    """A single reported difference."""

    change_type: ChangeType
    key: str
    label: str
    kind: str
    before: str | None = None
    after: str | None = None
    # Word-level runs for a modified block, as (op, text) pairs, so the UI can
    # highlight what changed inside a paragraph instead of showing two blobs.
    word_diff: list[tuple[str, str]] | None = None
    attribute_changes: dict[str, list[str | None]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["change_type"] = self.change_type.value
        if self.word_diff is not None:
            data["word_diff"] = [list(pair) for pair in self.word_diff]
        return data


# A commit's diff is stored as JSON in the database and rendered in a browser.
# Both degrade badly on a document rewritten end to end, so the change list is
# capped and the overflow reported as a count.
MAX_REPORTED_CHANGES = 500


@dataclass
class DiffResult:
    file_type: FileType
    changes: list[Change]
    added: int = 0
    removed: int = 0
    modified: int = 0
    unchanged: int = 0
    truncated: bool = False
    total_changes: int = 0
    property_changes: dict[str, list[str | int | None]] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return self.total_changes == 0 and not self.property_changes

    def summary_line(self) -> str:
        """A one-line summary, in the spirit of `git diff --stat`."""
        if self.is_empty:
            return "no content changes"
        parts = []
        if self.added:
            parts.append(f"+{self.added}")
        if self.removed:
            parts.append(f"-{self.removed}")
        if self.modified:
            parts.append(f"~{self.modified}")
        return " ".join(parts) or "formatting only"

    def to_dict(self) -> dict:
        return {
            "format": self.file_type.value,
            "summary": {
                "added": self.added,
                "removed": self.removed,
                "modified": self.modified,
                "unchanged": self.unchanged,
                "total_changes": self.total_changes,
                "line": self.summary_line(),
            },
            "truncated": self.truncated,
            "property_changes": self.property_changes,
            "changes": [change.to_dict() for change in self.changes],
        }


class DocumentHandler(Protocol):
    """What a format must implement to take part in diffing and merging."""

    file_type: FileType

    def extract(self, data: bytes) -> DocumentModel: ...


class DocumentParseError(Exception):
    """The file could not be parsed as its declared format."""


# ---------------------------------------------------------------- word diffing

# Split on whitespace but keep punctuation attached, so "report." vs "report"
# reads as one changed word rather than a changed word plus changed punctuation.
_WORD_RE = re.compile(r"\S+")


def tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text)


def word_diff(before: str, after: str) -> list[tuple[str, str]]:
    """Inline word-level diff of two strings as ``(op, text)`` runs.

    ``op`` is one of ``equal``, ``insert``, ``delete``. Adjacent tokens sharing
    an op are merged so the UI renders a phrase per highlight, not a word.
    """
    left, right = tokenize(before), tokenize(after)
    runs: list[tuple[str, str]] = []

    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, left, right).get_opcodes():
        if op == "equal":
            runs.append(("equal", " ".join(left[i1:i2])))
        elif op == "delete":
            runs.append(("delete", " ".join(left[i1:i2])))
        elif op == "insert":
            runs.append(("insert", " ".join(right[j1:j2])))
        else:  # replace: show it as a deletion followed by an insertion
            runs.append(("delete", " ".join(left[i1:i2])))
            runs.append(("insert", " ".join(right[j1:j2])))

    return [(op, text) for op, text in runs if text]


def similarity(before: str, after: str) -> float:
    """0..1 similarity, used to decide whether an edit is a rewrite."""
    if not before and not after:
        return 1.0
    return difflib.SequenceMatcher(None, before, after).ratio()
