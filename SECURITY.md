# Security

## Reporting a vulnerability

Please report privately rather than in a public issue: open a
[security advisory](https://github.com/yasir13001/vellum/security/advisories/new),
which is visible only to the maintainers until a fix exists.

Include what an attacker can do, and how to reproduce it. A proof of concept is
welcome but not required.

This is a volunteer project — expect an acknowledgement within a week, not
within an hour.

## What this software assumes

Vellum is built for a trusted local network. Read this before putting it
anywhere else.

**It expects to be on a LAN.** There is no rate limiting, no CAPTCHA, no email
verification, and no protection against a determined attacker who can already
reach the port. Exposing it to the internet without a reverse proxy doing
authentication in front of it is not a supported configuration.

**It defaults to plain HTTP.** Passwords and session tokens cross the network in
the clear unless you put TLS in front of it. See `docs/deployment.md`.

**Every signed-in user can read every document.** There are no per-document
permissions. Roles distinguish administrators from users, not one team's
documents from another's.

**Collabora needs `CAP_SYS_ADMIN`.** That capability is close to root on the
host. Run the container on a machine you control. The alternative
(`--o:mount_jail_tree=false`) avoids the capability but was measured at over 75
seconds per document on Docker Desktop, which is not usable.

## What it does do

- Passwords are hashed with **Argon2id**, cost parameters configurable.
- Refresh tokens are stored **hashed**; a database leak does not hand out live
  sessions. Rotation is enforced — a reused token is rejected and revoked.
- Sessions can be revoked, and disabling an account takes effect immediately
  rather than when the token expires.
- **WOPI access tokens are separate from session tokens**, scoped to one
  repository, one branch and one path. A leaked one can edit a single file, not
  the account. A session token is explicitly rejected as a WOPI token.
- Uploads are validated by **content**, not filename extension.
- Paths from folder uploads are normalised and traversal is rejected. Blobs are
  stored by hash, so a path is only ever a label.
- The first account becomes the administrator; subsequent registrations wait for
  approval, so an open port does not mean an open door.

## Supported versions

Pre-1.0. Fixes land on `main`; there are no maintained release branches yet.
