# PROMPT: Build a LAN-Based Collaborative Document Editor with Git-Like Version Control

Use this as the master prompt for yourself or an AI coding agent (e.g. Claude Code). It defines scope, architecture, data model, and a phased build plan for a self-hosted, LAN-only document collaboration platform.

---

## 0. Read This First — Scope Reality Check

The full literal ask — "all features of Word/Excel/PPT/PDF, in-browser, git-like branch/merge, multi-user" — is comparable to rebuilding Microsoft Office plus Git plus Google Docs. That is not a weekend project. Two viable strategies:

| | **Track A — Pragmatic (recommended)** | **Track B — Full Custom** |
|---|---|---|
| Editing engine | Embed **LibreOffice headless / OnlyOffice Document Server / Collabora CODE** (open-source, run on your own LAN server) to render & edit real .docx/.xlsx/.pptx/.pdf files in-browser | Build editors from scratch with ProseMirror/TipTap (docs), Luckysheet/x-spreadsheet (sheets), a custom slide canvas (ppt), pdf-lib (pdf) |
| Fidelity | Near-100% Word/Excel/PPT fidelity immediately | You will spend months and still miss edge cases (footnotes, pivot tables, animations, etc.) |
| Your job | Build the FastAPI orchestration layer, auth, storage, and **git-like version control on top of** the document server's save events | Build everything, including the editors themselves |
| Time to first working system | Weeks | Months to years |
| What you actually own/control | The workflow, versioning, merge UX, and access control — which is the actually novel part of this project | Everything, including reinventing solved problems |

**Recommendation:** Build Track A first. The interesting, differentiated engineering problem here is the git-like versioning and merge workflow for office documents — not re-drawing a ribbon toolbar. Track B remains documented below as an optional path per file type if you later want a lightweight in-house editor for one format (e.g. plain rich text).

The rest of this prompt is written so it works for either track — the version-control, backend, and multi-user layers are identical regardless of which editing engine you choose.

---

## 1. Objective

Design and build a self-hosted web application, running entirely on a local network (no internet dependency required), where:

- Any machine on the LAN can be designated as the **server** (Windows or Linux).
- Users **self-register** accounts on that server.
- Users open and edit Office-format files (docx, xlsx, pptx, pdf) through a web browser.
- Every save is captured as a **commit** (like Git): author, timestamp, diff, parent commit.
- Users can work on **independent copies/branches** of a file and **merge** their changes back later, with conflict detection and a resolution UI.
- The system works identically on Windows and Linux, both as server and as client.

---

## 2. Tech Stack (per your stated preferences)

- **Backend:** Python, FastAPI, async, Pydantic models, WebSockets for live status/notifications (not necessarily live co-editing — see §5).
- **Database:** PostgreSQL (relational integrity for users/commits/branches; JSONB columns for diff metadata). SQLite acceptable for a single-PC pilot before scaling to Postgres.
- **Frontend:** HTML/CSS/vanilla JS or a lightweight framework (Alpine.js/HTMX for simplicity, or React/Vue if you want a richer SPA) — your call, but keep it framework-light given this is an internal LAN tool.
- **Document engine (Track A):** OnlyOffice Document Server (Community Edition, Docker) or Collabora Online (CODE, Docker) — both expose a documented HTTP/WOPI-like API for embedding editors and hooking save events.
- **File diffing:** python-docx / python-pptx / openpyxl to parse structured content out of the OOXML (docx/xlsx/pptx are ZIP archives of XML — diff at the XML/content-model level, not raw bytes) for meaningful "git diff"-like output.
- **Server discovery on LAN:** zeroconf/mDNS (`python-zeroconf`) so client machines can auto-discover "which PC is the server" without manual IP entry — works cross-platform on Windows and Linux.
- **Auth:** JWT-based sessions, password hashing via `bcrypt`/`argon2`, roles (admin/user).
- **File storage:** server filesystem, one directory per repository/document, with the DB tracking commit metadata pointing to stored blob versions (content-addressed storage, like Git's object store — hash the file, store once, dedupe identical versions).

---

## 3. Core Feature Breakdown

### 3.1 User Registration & Auth
- Self-service registration (username/email + password), first registered user auto-promoted to admin, or admin approval step to prevent LAN abuse.
- JWT access + refresh tokens; session tied to server instance (no cross-server accounts unless you build federation, which is out of scope).
- Password reset flow doesn't need email (LAN, no internet) — use an admin-reset mechanism instead.

### 3.2 Server Discovery & Deployment
- The FastAPI server runs as a service (systemd unit on Linux, Windows Service or NSSM-wrapped `.exe` on Windows) or via Docker Compose on either OS.
- Broadcast presence via mDNS so clients can find `http://<servername>.local:8000` automatically.
- Provide a simple installer/setup script per OS documented in your final README.

### 3.3 Document Repository Model (the "git-like" core)
Model this directly on Git's object model, adapted for binary office files:

- **Repository** = one logical document (e.g. "Q3_Report.docx"), owns a history graph.
- **Commit** = a saved snapshot: `id`, `parent_id(s)`, `author_id`, `timestamp`, `message`, `content_hash`, `diff_summary`.
- **Branch** = a named pointer to a commit, used when a user wants to work independently before merging.
- **Blob storage** = actual file bytes stored content-addressed (SHA-256 of file contents as filename), so identical versions are stored once.
- **Diff** = computed by unpacking the OOXML and diffing structured content (paragraphs/runs for docx, cells for xlsx, slides/shapes for pptx) — not a binary diff, which is useless for humans.
- **Merge** = three-way merge at the structural level (base, ours, theirs) with auto-merge for non-overlapping changes and a **conflict resolution UI** for overlapping edits (side-by-side, pick-a-version or manual patch, similar to a simplified Git merge tool).

### 3.4 Editing Layer
- Track A: embed the document server's editor iframe/API; hook its "document saved" webhook to trigger your commit-creation logic in FastAPI.
- Track B (optional, per format, later): rich text via TipTap/ProseMirror for docx-equivalent content; Luckysheet or x-spreadsheet for xlsx-equivalent; treat pptx and full pdf editing as stretch goals — these are the hardest to do well from scratch.

### 3.5 Collaboration Model — clarify intent
Your description ("each user works on one file, changes get merged later") is **asynchronous branch-and-merge**, not real-time simultaneous editing (that would be Google-Docs-style CRDT/OT, a different and harder problem). Recommended default:
- User "checks out" a file → creates/switches to a personal branch.
- Edits happen locally in their session, autosaved as commits on their branch.
- User "merges" back to main → triggers the diff/merge flow above.
- Optionally add a live "who's editing what" presence indicator via WebSockets (cheap, high value) without implementing full real-time co-editing.

### 3.6 File Type Support Priority
Build and test in this order — don't parallelize all four formats at once:
1. **.docx** (richest tooling in Python via python-docx, most common use case)
2. **.xlsx** (openpyxl, structured diffing is tractable)
3. **.pdf** (view/annotate first; true "editing" of PDFs is inherently limited — treat as annotation + form-fill, not WYSIWYG rewriting)
4. **.pptx** (hardest to diff/merge meaningfully — shapes/positions/animations don't diff like text; scope this last and possibly keep it "whole-file replace" rather than granular merge)

---

## 4. Database Schema (starting point)

```
users(id, username, email, password_hash, role, created_at)
repositories(id, name, owner_id, file_type, created_at)
branches(id, repository_id, name, head_commit_id)
commits(id, repository_id, parent_commit_id[], author_id, message, content_hash, diff_json, created_at)
blobs(content_hash PK, storage_path, size, created_at)
merge_conflicts(id, repository_id, source_branch_id, target_branch_id, conflict_data_json, status, resolved_by, resolved_at)
sessions(id, user_id, token, expires_at)
```

---

## 5. Non-Functional Requirements

- **Cross-platform:** identical behavior on Windows Server/10/11 and Linux (Ubuntu/Debian) for both server and client roles. Test both.
- **Robustness:** every write path (commit, merge, file save) must be atomic — no partial commits on crash/power loss. Use DB transactions + write-temp-then-rename for blob storage.
- **Concurrency safety:** file-level locking or optimistic concurrency (version check on save) to prevent silent overwrite when two users save near-simultaneously outside the branch model.
- **Backups:** since this is the only copy of users' work, document a backup strategy for the Postgres DB and blob storage directory (e.g. nightly `pg_dump` + rsync).

---

## 6. Testing Plan

- **Unit tests:** diff/merge logic per file type (docx paragraph diff, xlsx cell diff), auth flows, commit creation.
- **Integration tests:** full cycle — register → create repo → branch → edit → commit → merge → conflict → resolve, run against a real Postgres test DB.
- **Cross-platform tests:** run the full suite on both a Windows and a Linux host; specifically test mDNS discovery and file path handling (Windows path separators, case-insensitivity) since these are the most common cross-platform footguns.
- **Concurrency/load tests:** simulate multiple users committing to the same branch simultaneously; verify no data loss and correct conflict detection.
- **Merge conflict tests:** deliberately construct overlapping edits (same paragraph/cell changed on two branches) and verify the conflict is detected and surfaced, not silently overwritten.

---

## 7. Deliverable Ask (what to request from the build)

1. Architecture diagram (server, DB, document engine, client) — Windows and Linux deployment paths.
2. Full DB schema + migrations.
3. FastAPI backend: auth, repo/branch/commit/merge endpoints, webhook receiver from the document engine.
4. Frontend: login/register, file browser, editor embed, commit history view (like `git log`), branch/merge UI with conflict resolution screen.
5. Deployment scripts/docs for both OS as server.
6. Test suite covering §6.
7. A written milestone plan phased as: (1) auth + file storage + manual commit, (2) diff/merge engine for docx only, (3) document-engine embed for real editing, (4) extend to xlsx, (5) pdf, (6) pptx, (7) presence/notifications, (8) hardening + backups.

---

## 8. Open Decisions to Make Before Building

- Track A vs Track B (recommend A) — this determines almost everything else.
- Postgres from day one, or SQLite-first for a single-PC pilot?
- How much merge conflict UI sophistication is actually needed for your team size — a small LAN team might be fine with "last commit wins, view diff, manually re-apply" rather than a full three-way auto-merge, which is a significant engineering investment on its own.
