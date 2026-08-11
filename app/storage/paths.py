"""Normalising and validating paths inside a repository.

Paths arrive from browser folder uploads, which means they arrive from a user's
filesystem: backslashes on Windows, ``..`` segments, absolute paths, stray
whitespace. They are stored as text and later used to build download URLs and
editor identifiers, so they are normalised once here rather than defended
against in every place that touches them.

Nothing here writes to disk — blobs are content-addressed and stored by hash, so
a path is only ever a label. That is precisely why traversal has to be rejected
at the boundary: it would never escape the blob store, it would quietly poison
the repository listing instead.
"""

from __future__ import annotations

MAX_PATH_LENGTH = 1024
MAX_SEGMENT_LENGTH = 255

# Reserved on Windows regardless of extension; a repository containing one could
# not be checked out onto a Windows machine, which this project explicitly targets.
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

# Illegal in Windows filenames; control characters are rejected separately.
_ILLEGAL_CHARACTERS = set('<>:"|?*\\')


class InvalidPathError(Exception):
    """The path cannot be stored safely, or cannot exist on a target platform."""


def normalise_path(raw: str) -> str:
    """Return a clean repository-relative path, or raise InvalidPathError.

    Accepts what a folder upload actually produces and rejects what cannot be
    represented: traversal, absolute paths, empty or reserved segments.
    """
    if raw is None:
        raise InvalidPathError("a path is required")

    # Windows separators arrive from Windows browsers; store one spelling.
    candidate = raw.replace("\\", "/").strip()

    if not candidate:
        raise InvalidPathError("a path is required")
    if candidate.startswith("/"):
        raise InvalidPathError(f"{raw!r} is absolute; paths are relative to the repository")
    if ":" in candidate.split("/")[0] and len(candidate.split("/")[0]) == 2:
        raise InvalidPathError(f"{raw!r} names a drive; paths are relative to the repository")

    segments: list[str] = []
    for segment in candidate.split("/"):
        if segment in ("", "."):
            # Collapse "a//b" and "a/./b" rather than refusing them: both are
            # ordinary output from a folder picker, and neither is ambiguous.
            continue
        if segment == "..":
            raise InvalidPathError(f"{raw!r} escapes the repository")
        _validate_segment(segment, raw)
        segments.append(segment)

    if not segments:
        raise InvalidPathError(f"{raw!r} does not name a file")

    path = "/".join(segments)
    if len(path) > MAX_PATH_LENGTH:
        raise InvalidPathError(f"path is longer than {MAX_PATH_LENGTH} characters")
    return path


def _validate_segment(segment: str, raw: str) -> None:
    if len(segment) > MAX_SEGMENT_LENGTH:
        raise InvalidPathError(f"{segment!r} is longer than {MAX_SEGMENT_LENGTH} characters")
    if any(ord(character) < 32 for character in segment):
        raise InvalidPathError(f"{raw!r} contains control characters")
    illegal = _ILLEGAL_CHARACTERS.intersection(segment)
    if illegal:
        listed = " ".join(sorted(illegal))
        raise InvalidPathError(f"{raw!r} contains characters a filename cannot hold: {listed}")
    # A trailing dot or space is silently dropped by Windows, so two paths that
    # look different here would collide once checked out.
    if segment != segment.rstrip(". "):
        raise InvalidPathError(f"{segment!r} ends with a dot or space")
    if segment.split(".")[0].lower() in _WINDOWS_RESERVED:
        raise InvalidPathError(f"{segment!r} is a reserved name on Windows")


def strip_common_root(paths: list[str]) -> list[str]:
    """Drop the wrapping folder that a folder upload includes in every path.

    Picking ``Q3-Report/`` yields ``Q3-Report/draft.docx``, and keeping that
    prefix would nest every repository one level deeper than the user chose. It
    is only removed when *every* path shares it, so a genuine top-level folder
    inside the selection survives.
    """
    if len(paths) < 2:
        # A single file has no common structure to speak of; keep it as given.
        return paths

    roots = {path.split("/")[0] for path in paths if "/" in path}
    if len(roots) != 1 or any("/" not in path for path in paths):
        return paths

    root = f"{roots.pop()}/"
    return [path[len(root):] for path in paths]
