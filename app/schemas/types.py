"""Custom Pydantic field types."""

from __future__ import annotations

from typing import Annotated

import email_validator
from email_validator import EmailNotValidError, validate_email
from pydantic import AfterValidator

# `.local`, `.localhost` and `.test` are precisely the domains a LAN deployment
# uses, so they are removed from the library's reserved list. `invalid`, `arpa`
# and `onion` stay rejected — those are never a real mailbox anywhere.
# Rebinding this module-level list is the customization hook email-validator
# documents; `syntax.py` re-reads it on every call.
email_validator.SPECIAL_USE_DOMAIN_NAMES = [
    name
    for name in email_validator.SPECIAL_USE_DOMAIN_NAMES
    if name not in {"local", "localhost", "test"}
]


def _validate_lan_email(value: str) -> str:
    """Validate an address without assuming it is reachable from the internet.

    Pydantic's ``EmailStr`` insists on a globally deliverable domain, which
    rejects exactly the addresses this product's users have — ``bob@office.local``,
    ``admin@nas``, anything under a special-use TLD. This server has no internet
    access and never sends mail, so syntax is the only thing worth enforcing.
    """
    try:
        result = validate_email(
            value,
            check_deliverability=False,
            globally_deliverable=False,
        )
    except EmailNotValidError as exc:
        raise ValueError(str(exc)) from exc
    return result.normalized


# Normalizes case and Unicode form, so uniqueness checks compare like with like.
LanEmail = Annotated[str, AfterValidator(_validate_lan_email)]
