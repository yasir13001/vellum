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
| M3 | Structural `.docx` diff engine | ✅ done |
| M4 | Three-way merge + conflict resolution | ✅ done |
| M5 | Web UI (Jinja2 + HTMX + Alpine.js) | ✅ done |
| M6 | Collabora CODE integration via a WOPI host | ✅ done |
| M7 | `.xlsx`, `.pdf`, `.pptx` handlers | ⏳ next |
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

Open <http://localhost:8000/> for the web UI, or <http://localhost:8000/api/docs> for the
interactive API.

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
| `GET` | `/repositories/{id}/diff` | Structural diff between two revisions |
| `GET` | `/repositories/{id}/content` | Download a branch's current version |

## Structural diffing (M3)

Office files are ZIP archives of XML, so a byte diff is useless — resaving an
untouched document changes compression and part ordering without changing a word.
Documents are instead reduced to an ordered list of **blocks** (a paragraph, a table
cell, later a spreadsheet cell) and compared at that level.

Blocks are aligned with `difflib.SequenceMatcher` rather than by position, which is
what makes an inserted paragraph read as *one addition* instead of rewriting every
paragraph below it. Within a replaced region, old and new blocks are paired by
similarity, so a reworded sentence comes back as a single edit carrying a word-level
diff — and unrelated replacement text is *not* paired, avoiding nonsense word diffs.

Table cells are extracted too. `python-docx`'s `Document.paragraphs` skips tables
entirely, which would silently miss most of the content in a typical report.

A real edit produces output like:

```
summary: +1 ~3

[modified] Paragraph 3 (paragraph)
           Revenue grew by [-5%-] {+12%+} compared with the previous quarter.
[modified] Paragraph 4 (paragraph)
           Costs remained flat across [-all-] {+most+} departments.
[added   ] Paragraph 5 (paragraph)
           + A one-off restructuring charge is excluded from these figures.
[modified] Table 1, row 2, column 2 (table-cell)
           [-1200-] {+1450+}
```

Every commit stores this diff against its first parent in `commits.diff_json`, so
history renders without re-parsing documents. Two deliberate constraints:

- **Diffing never blocks a save.** If a document cannot be parsed, the commit still
  succeeds and the reason is recorded on the commit. Losing a user's save because a
  diff failed would be the worse outcome.
- **Change lists are capped** at 500 entries with the true total reported, so
  rewriting a large document cannot put an unbounded blob in the database.

The same block model is what the three-way merge (M4) operates on, so adding a
format means writing one extractor rather than a second diff and merge engine.

## Branch-and-merge workflow (M4)

The merge is `diff3` applied to document blocks. Both branches are diffed against
their **merge base** — the last commit they agreed on — which is what makes the
distinction that matters: comparing the two branches to each other can only say
*"these differ"*; comparing both to their common ancestor says *who changed what*.

| Situation | Outcome |
|---|---|
| Only one branch touched a block | That edit is taken. No human involvement. |
| Both made the *same* edit | Taken once. Not a conflict, not duplicated. |
| Both edited the block differently | **Conflict** |
| One edited, the other deleted | **Conflict** — keeping it resurrects deleted content, dropping it discards an edit |
| Both inserted different content at the same point | **Conflict** |
| Target branch never moved | **Fast-forward** — the pointer advances, no merge commit |

**Nothing is auto-resolved when both sides touched the same block.** Silently picking
a winner is the worst thing a system like this can do: the loser's work vanishes
with no trace.

Conflicts are resolved by choosing `ours`, `theirs`, `base`, or `manual` with typed
text — so a reviewer can write a combined sentence rather than discarding one side
wholesale. Choosing the side that deleted a block is how "accept the deletion" is
expressed.

Two safeguards worth calling out:

- **Analysis is pinned to three commits.** A merge waiting on human resolution can go
  stale, so completing it re-checks that both branches are still where the analysis
  assumed and refuses otherwise — it will not merge a version nobody reviewed.
- **The merged file is a real document.** Rather than synthesising a `.docx` from
  scratch (losing styles, numbering, headers), the merge is applied *to the target
  branch's actual document*: paragraphs are rewritten, inserted or removed in place,
  so formatting the merge did not touch survives.

Known limits, scoped rather than faked: table *cell text* merges, but a row added on
one branch is not grafted into the other's table; and a paragraph's formatting
follows the target branch's document.

### API surface (M4)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/repositories/{id}/merges` | List merge requests |
| `POST` | `/repositories/{id}/merges` | Analyse a merge (writes nothing) |
| `GET` | `/repositories/{id}/merges/{mid}` | Status and conflict list |
| `POST` | `/repositories/{id}/merges/{mid}/resolve` | Record decisions (partial allowed) |
| `POST` | `/repositories/{id}/merges/{mid}/complete` | Apply and move the target branch |
| `POST` | `/repositories/{id}/merges/{mid}/abandon` | Discard the merge request |

## Web UI (M5)

Server-rendered Jinja2 with HTMX and Alpine.js. **No build step and no node_modules** —
deploying is copy-the-folder. Both libraries and the stylesheet are **vendored into
`app/static/`**, never loaded from a CDN, because the server is expected to run with no
internet access at all.

The JSON API moved under `/api` so the UI can own the root paths: `/repositories/{id}`
is a page for a person, `/api/repositories/{id}` is JSON for a script. Both call the
same service layer — the UI is a second presentation, not a parallel implementation.

Screens:

| Path | What it does |
|---|---|
| `/login`, `/register` | First visitor is told they will become the administrator |
| `/repositories` | Document browser with branch/commit counts and last change |
| `/repositories/{id}` | Branches, commit form, branch-off form, merges, `git log` history |
| `/repositories/{id}/commits/{cid}` | One version, with its word-level diff and parents |
| `/repositories/{id}/compare` | Any two revisions side by side |
| `/repositories/{id}/merges/{mid}` | **Conflict resolution** — see below |
| `/admin/users` | Approve, disable, promote, reset passwords |

### Sessions

The API takes a bearer token; a browser can't hold one conveniently, so the UI uses
HttpOnly `SameSite=Lax` cookies. Two consequences:

- Signed-out browsers get the **login form**, not a JSON 401. A signed-in user who
  lacks permission gets bounced back with an **explanation** — bouncing them to the
  login form would silently drop the message, since login just redirects them onward.
- Access tokens expire in 30 minutes, which would otherwise sign people out mid-task.
  When the access token is stale but the refresh cookie is good, the request is bounced
  through `/session/refresh`, which rotates the pair and returns the user to the page
  they asked for. A *dead* refresh token clears the cookies, so it can't ping-pong.
- `?next=` only accepts same-site paths — otherwise the login form is an open redirect.

## In-browser editing (M6)

Collabora CODE renders and edits the document; this codebase is the other half of the
WOPI contract. **Every save from the editor becomes a commit** — that is the whole
point, and it is what turns an ordinary document server into a versioned one.

```
GET  /wopi/files/{id}           CheckFileInfo — metadata and permissions
GET  /wopi/files/{id}/contents  GetFile
POST /wopi/files/{id}/contents  PutFile  → creates a commit
POST /wopi/files/{id}           LOCK / GET_LOCK / REFRESH_LOCK / UNLOCK
GET  /wopi/status               is editing configured, and for which types
```

### Configuration: three URLs, not one

This is the usual reason a WOPI setup fails, so they are deliberately separate:

| Setting | Who uses it |
|---|---|
| `COLLAB_COLLABORA_PUBLIC_URL` | the **browser**, loading the editor |
| `COLLAB_COLLABORA_INTERNAL_URL` | **this server**, fetching discovery (a container name under Docker) |
| `COLLAB_WOPI_HOST_URL` | **Collabora**, calling back to this server |

`COLLAB_WOPI_HOST_URL` must never be `localhost` — inside the Collabora container that
resolves to Collabora itself. Use the LAN address or the compose service name.

Leave these unset and editing is simply off: the editor page says so and points at the
download/edit/upload path, which always works.

**Collabora is a separate server.** This application embeds it; it does not render
documents itself. Nothing appears in the editor unless that container is running *and*
the browser can reach it.

The quickest way to run both, with the three URLs set correctly for you:

```powershell
.\scripts\run-dev.ps1                      # Windows — auto-detects your LAN address
.\scripts\run-dev.ps1 -ServerHost 192.168.1.50
.\scripts\run-dev.ps1 -NoEditing           # skip Collabora entirely
```

```bash
./scripts/run-dev.sh                       # Linux/macOS
SERVER_HOST=192.168.1.50 ./scripts/run-dev.sh
```

Or the full stack in containers:

```bash
SERVER_HOST=192.168.1.50 COLLAB_SECRET_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(48))") \
  docker compose up -d
```

### Serving other machines on the LAN

Run the script with no `-ServerHost` and it uses this machine's LAN address for all
three URLs. Colleagues then open `http://<that address>:8000`.

Two things have to be true for them, beyond the server running:

1. **Inbound ports are allowed.** The app listens on 8000 and Collabora on 9980; a
   colleague needs both, because the editor iframe is loaded from 9980 by *their*
   browser. In an elevated PowerShell:

   ```powershell
   New-NetFirewallRule -DisplayName "Collaborator app"    -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow -Profile Private,Domain
   New-NetFirewallRule -DisplayName "Collabora editor"    -Direction Inbound -Protocol TCP -LocalPort 9980 -Action Allow -Profile Private,Domain
   ```

   `Private,Domain` deliberately excludes public networks.

2. **The address does not move.** The server's IP is baked into the editor URLs at
   startup, so a DHCP lease that changes leaves everyone with a dead editor. Best fix
   is a **DHCP reservation on the router**, tying this machine's MAC to one address —
   no client-side configuration and no risk of an address conflict. Failing that, a
   static IP on the adapter works; pick something outside the router's DHCP pool.

### Troubleshooting the editor

**"127.0.0.1 refused to connect" / the iframe cannot load.** Collabora builds its
`urlsrc` from the `Host` header of the *discovery* request, and this server fetches
discovery over `COLLAB_COLLABORA_INTERNAL_URL` — under Docker, a service name no browser
can resolve. The editor URL is therefore rewritten to `COLLAB_COLLABORA_PUBLIC_URL`
before it reaches the page. If you see an internal name in the iframe URL, that setting
is wrong or missing. It must be an address **the user's browser** can reach: not
`localhost` or `127.0.0.1` unless the browser is on the server itself.

**Editor hangs on "Connecting… 0%".** Collabora needs `CAP_SYS_ADMIN` to bind-mount a
jail per open document. Without it `coolmount` fails and the editor hangs forever —
**having never contacted the WOPI host**, so nothing in this application's logs explains
it. The first document often works because a jail is pre-warmed at startup, which makes
the failure look intermittent. Check with:

```bash
docker logs collabora | grep coolmount   # expect no output
```

The documented alternative `--o:mount_jail_tree=false` copies the jail tree instead and
needs no capability, but measured on Docker Desktop/WSL2 it took **over 75 seconds per
document** before ForKit was killed as unresponsive. It is not a usable default; the
compose file grants `SYS_ADMIN`.

### Design notes

- **WOPI tokens are not session tokens.** They travel in query strings and are handed
  to the document server, so they are issued separately and scoped to one repository
  *and one branch* — a leaked WOPI token can edit one document, not the account. A
  session token is explicitly rejected as a WOPI token.
- **The token is POSTed into the iframe, never put in the URL**, keeping it out of
  browser history, referrer headers and access logs.
- **`Version` is the head commit id.** Collabora caches on it; a `Version` that does not
  move when content does serves users a stale document.
- **Locking is implemented properly**, including returning the current lock in
  `X-WOPI-Lock` on a 409. Hosts that skip this cause editors to fail saves silently.
  Locks expire, so a crashed browser cannot hold a document forever.
- **Save As and Rename return 501.** Both would create a document outside the
  repository's history, which is the one thing this system exists to prevent.
- Autosave fires constantly, so an unchanged save is a no-op rather than an empty commit.

### Verification status

Covered by 38 tests, including a replay of the full sequence Collabora performs and a
test asserting the token the editor page embeds authenticates against the WOPI endpoint.

**Verified against a real Collabora CODE container** (26.04.2.4):

- our discovery parser reads Collabora's actual XML — 95 file types, `docx` → `edit`
- the editor loads and renders the document from our `GetFile`, with its full ribbon
- a save driven through Collabora's `postMessage` API **arrived at `PutFile` and became a
  commit**, authored by the signed-in user

That last step is the claim the whole module rests on, and it now holds end to end.

### What real Collabora taught us

LibreOffice **rewrites the entire OOXML package on save**. The bytes come back completely
different — different compression, different part ordering — so the content hash changes
and a commit is created even when nobody typed anything.

The structural diff handles this exactly as intended: it reported **"no content changes",
8 blocks unchanged**. A byte-level diff would have shown the whole document as rewritten,
which is precisely why §3.3 of the brief calls for structural diffing.

Such a commit is deliberately **kept, not discarded**. The block model does not capture
everything a document can contain — headers, footers, margins, images, embedded objects —
so an empty structural diff does not prove nothing changed. Dropping the save to keep
history tidy could silently lose real work, which is the one failure this system exists
to prevent. History labels it `no content changes` instead.

### The conflict screen

The screen that justifies the whole project. For each conflict it shows the **common
ancestor** both branches started from, then **ours** and **theirs** side by side, and
asks for a decision: keep one side, revert to the original, or write combined wording
yourself. Partial resolution is fine — decisions are saved, and completion stays
disabled until nothing is outstanding.

## Database migrations

SQLite deployments create their schema on startup. For PostgreSQL, run migrations
explicitly:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

Alembic reads `COLLAB_DATABASE_URL` from the same settings object as the app, so
there is no second place to configure the connection.
