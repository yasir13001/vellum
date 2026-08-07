"""Guards on the shipped shell scripts.

These run on operators' machines, often before anything else works, so a script
that fails to parse is the worst possible first impression.
"""

from __future__ import annotations

from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def powershell_scripts() -> list[Path]:
    return sorted(SCRIPTS.glob("*.ps1"))


def shell_scripts() -> list[Path]:
    return sorted(SCRIPTS.glob("*.sh"))


def test_there_are_scripts_to_check() -> None:
    assert powershell_scripts(), "expected at least one .ps1 in scripts/"
    assert shell_scripts(), "expected at least one .sh in scripts/"


@pytest.mark.parametrize("script", powershell_scripts(), ids=lambda p: p.name)
def test_powershell_scripts_are_pure_ascii(script: Path) -> None:
    """Windows PowerShell 5.1 reads .ps1 as the system ANSI codepage unless the
    file has a BOM. A UTF-8 em dash then decodes to a smart quote, which
    PowerShell treats as a string delimiter — the script fails to parse, and the
    reported line number points somewhere else entirely.

    Staying ASCII removes the dependency on codepages and BOMs altogether.
    """
    raw = script.read_bytes()
    offenders = [(i, b) for i, b in enumerate(raw) if b > 127]

    assert not offenders, (
        f"{script.name} contains {len(offenders)} non-ASCII byte(s), first at offset "
        f"{offenders[0][0] if offenders else '-'}. Use plain ASCII (e.g. '-' not an em dash)."
    )


@pytest.mark.parametrize("script", shell_scripts(), ids=lambda p: p.name)
def test_shell_scripts_use_unix_line_endings(script: Path) -> None:
    """A .sh with CRLF fails on Linux with a confusing 'bad interpreter' error."""
    assert b"\r\n" not in script.read_bytes(), f"{script.name} has CRLF line endings"


@pytest.mark.parametrize("script", shell_scripts(), ids=lambda p: p.name)
def test_shell_scripts_have_a_shebang(script: Path) -> None:
    assert script.read_bytes().startswith(b"#!"), f"{script.name} is missing a shebang"
