# Collaborator

A self-hosted, LAN-only collaborative editor for Office documents, with **git-like
version control** — every save is a commit, users work on branches, and changes are
merged back with structural diffing and conflict resolution.

Built following **Track A** of the project brief: real editing fidelity comes from an
embedded open-source document engine (Collabora CODE), while this codebase owns the
part that is actually novel — the versioning, merge workflow, and access control.

## Status

| Module | Scope | State |
|---|---|---|
| M1 | Auth: registration, JWT sessions, roles, admin approval and password reset | ✅ done |
| M2 | Content-addressed blob store, repositories, branches, commits | ✅ done |
| M3 | Structural `.docx` diff engine | ⏳ next |
| M4 | Three-way merge + conflict resolution | ⏳ |
| M5 | Web UI (Jinja2 + HTMX + Alpine.js) | ⏳ |
| M6 | Collabora CODE integration via a WOPI host | ⏳ |
| M7 | `.xlsx`, `.pdf`, `.pptx` handlers | ⏳ |
| M8 | mDNS LAN discovery + WebSocket presence | ⏳ |
| M9 | Deployment scripts, backups, cross-platform pass | ⏳ |

## Stack

- **Backend:** Python 3.11+, FastAPI (async), Pydantic v2
- **Database:** SQLAlchemy 2.0 async + Alembic. SQLite by default for a single-PC
  pilot; switch to PostgreSQL by changing `COLLAB_DATABASE_URL` only — JSON columns
  are declared as `JSON` with a `JSONB` variant, so no model changes are needed.
- **Auth:** Argon2id password hashing, JWT access tokens + rotating opaque refresh tokens
- **Frontend:** server-rendered Jinja2 with HTMX/Alpine.js (no build step)
- **Document engine:** Collabora CODE (Docker), integrated as a WOPI host

## Quick start

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env          # then set COLLAB_SECRET_KEY

uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open <http://localhost:8000/docs> for the interactive API.

Binding to `0.0.0.0` is what makes the server reachable from other machines on the
LAN. Until mDNS discovery lands (M8), clients connect via `http://<server-ip>:8000`.

### Running the tests

```bash
pytest            # whole suite
pytest -q tests/test_auth_api.py
```

Tests use a throwaway SQLite file per test and never touch your real database.

## Authentication model

- The **first account to register becomes an active administrator** — on a fresh
  server there is nobody to approve it.
- Every account after that is created as `pending` and needs admin approval before it
  can sign in. Set `COLLAB_REQUIRE_ADMIN_APPROVAL=false` on a trusted LAN to skip this.
- There is no email on a LAN, so **password recovery is an admin action**:
  `POST /admin/users/{id}/password`.
- Access tokens are short-lived JWTs. Refresh tokens are opaque, stored only as a
  SHA-256 digest, and **rotate on every use** — replaying a consumed refresh token
  fails. Changing a password, disabling an account, or an admin reset revokes every
  live session.

### API surface (M1)

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/auth/register` | Self-service registration |
| `POST` | `/auth/login` | Sign in by username **or** email |
| `POST` | `/auth/refresh` | Rotate the token pair |
| `POST` | `/auth/logout` | Revoke one refresh token |
| `GET` | `/auth/me` | Current account |
| `POST` | `/auth/password` | Change own password |
| `GET` | `/auth/config` | Registration rules, for the UI |
| `GET` | `/admin/users` | List users (`?status=pending`) |
| `POST` | `/admin/users/{id}/approve` | Approve a pending account |
| `PATCH` | `/admin/users/{id}` | Change role or status |
| `POST` | `/admin/users/{id}/password` | Admin password reset |
| `POST` | `/admin/users/{id}/sessions/revoke` | Force sign-out everywhere |

## The version-control model (M2)

Modelled directly on Git's object model, adapted for binary office files:

- A **repository** is one logical document (`Q3_Report.docx`) owning a history graph.
- A **commit** is an immutable snapshot: author, message, timestamp, parents, and the
  content hash of the file at that point. Nothing is ever updated after insert.
- A **branch** is a movable named pointer to a commit — the "personal copy" a user
  checks out before merging back.
- A **blob** is the file's bytes, stored content-addressed under the SHA-256 of its
  content. Identical versions are stored **once**, across every repository and branch.

Commits carry parents through a join table rather than a single column, because a
merge commit has two. Parent *order* is preserved: position 0 is the branch merged
into, which is what makes first-parent history and merge-base lookup well defined.

### Durability and concurrency

- Blobs are written to a temp file, fsynced, then moved into place with `os.replace`,
  which is atomic on both NTFS and POSIX. A crash mid-upload leaves a stray temp file
  (swept at startup), never a truncated blob a commit already points at.
- The blob is always written **before** the commit row referencing it. The reverse
  order could leave a commit pointing at bytes that do not exist.
- Every request runs in one DB transaction, so a commit plus its branch-head move
  either both land or neither does.
- Saves can pass `expected_head_id` for **optimistic concurrency**: if someone else
  committed to the branch in the meantime, the save is rejected with `409` instead of
  silently overwriting their work.
- Uploads are validated against their actual bytes, not the filename — a `.xlsx`
  renamed to `.docx` is rejected at the boundary rather than crashing the diff engine.
- Re-saving byte-identical content is a no-op, not an empty commit. Document editors
  fire save events liberally.

### API surface (M2)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/repositories` | List documents |
| `POST` | `/repositories` | Create a document from an upload (seeds `main`) |
| `GET` | `/repositories/{id}` | Detail: branches + commit count |
| `GET` | `/repositories/{id}/branches` | List branches |
| `POST` | `/repositories/{id}/branches` | Branch off a branch or a commit |
| `DELETE` | `/repositories/{id}/branches/{name}` | Delete a branch (not the default) |
| `GET` | `/repositories/{id}/commits` | History, newest first (`git log`) |
| `POST` | `/repositories/{id}/commits` | Save a new version |
| `GET` | `/repositories/{id}/commits/{id}` | One commit's metadata |
| `GET` | `/repositories/{id}/commits/{id}/content` | Download that exact version |
| `GET` | `/repositories/{id}/content` | Download a branch's current version |

## Database migrations

SQLite deployments create their schema on startup. For PostgreSQL, run migrations
explicitly:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

Alembic reads `COLLAB_DATABASE_URL` from the same settings object as the app, so
there is no second place to configure the connection.
