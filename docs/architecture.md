# Architecture

Vellum is Git's object model, applied to Office documents, with a document
server bolted onto the editing end.

```
     browser ──────────────► Vellum (FastAPI)
        │                       │      │
        │                       │      └──► blob store (content-addressed files)
        │                       └─────────► database (users, commits, branches)
        │
        └───────────────────► Collabora CODE (container)
                                    │
                                    └──── WOPI callbacks ──► Vellum
```

The browser talks to **both** Vellum and Collabora directly, and Collabora talks
back to Vellum. That triangle is why three separate URLs exist in the
configuration, and why getting one wrong breaks editing in a way the logs of the
other two cannot explain.

---

## The object model

Deliberately Git's, because the problem is the same one.

```
Blob         bytes, addressed by SHA-256. Stored once, however many
             commits reference them.

CommitEntry  one path in one commit: path -> blob. The "tree".

Commit       an immutable snapshot: every file present at that version,
             its author, message, parents and diff summary.

Branch       a named pointer at a commit.

Repository   one document, or one folder of documents.
```

Three properties fall out of this, and they are the reason for the design:

**A commit is complete, not a delta.** Every file present at that version has a
row, not just the changed ones. Any commit can be restored on its own, and any
two compared, without walking history.

**Unchanged files are free.** A commit that edits one file in a folder carries
every other path forward pointing at the blob it already had. Three edits to one
file in a three-file folder add three blobs, not nine.

**History is append-only.** Nothing is ever updated after insert. A revert is a
new commit that restores old bytes; the versions reverted away from stay in the
log and can themselves be restored. Undo is never a dead end.

### One model for documents and folders

A single document is a tree of one. Listings, per-file download, diffing and the
editor need no second code path — only the UI and the question of whether a
commit may change *which* files exist depend on the kind.

---

## Diffing

A byte diff of two `.docx` files is noise: they are ZIP archives, and saving
without editing changes compression and part ordering. LibreOffice rewrites the
whole package on every save.

So documents are unpacked and compared structurally — paragraphs and runs for
`.docx`, cells for `.xlsx` — and the result is what a person would call a
change. Round-tripping a document through the editor without typing anything
reports **no content changes**, where a byte diff would report the entire file.

Formats without a structural engine (`.pdf`, and images) are versioned but not
parsed. History says a file changed and does not invent an explanation.

Such a commit is **kept, not discarded**. An empty structural diff is not proof
nothing changed — the model does not capture headers, margins or embedded
objects — and dropping the save to keep history tidy could lose real work.

---

## Merging

Three-way, per path, at the structural level: base, ours, theirs.
Non-overlapping edits merge automatically. Overlapping ones become conflicts
with a resolution screen, rather than one side silently winning.

The base is the merge base of the two branches, found by walking parents — the
same computation Git does.

---

## Editing

Collabora renders and edits; Vellum is the other half of the WOPI contract. The
integration point that matters is `PutFile`: **every save from the editor becomes
a commit.**

Details that are easy to get wrong and expensive to debug:

- **WOPI tokens are not session tokens.** They travel in query strings and are
  handed to the document server, so they are issued separately and scoped to one
  repository, one branch and one path. A leaked one can edit one file.
- **`Version` is the head commit id.** Collabora caches on it; a `Version` that
  does not move when content does serves a stale document.
- **Locking is implemented properly**, including returning the current lock in
  `X-WOPI-Lock` on a 409. Hosts that skip it cause editors to fail saves with no
  visible reason.
- **Save As and Rename return 501.** Both would create a document outside the
  repository's history.

---

## Concurrency and durability

**Optimistic concurrency, not locking.** A save states which commit it was based
on and is rejected if the branch has moved. Nothing is silently overwritten, and
nobody has to remember to release a lock.

**Blobs are written before the commit row that references them.** A crash
between the two leaves an unreferenced blob, which is harmless and reclaimable.
The reverse order would leave a commit pointing at bytes that do not exist.

**Every write path is one transaction.** Service functions take a session and
leave committing to the caller, so store-blob → write-commit → move-branch-head
either lands completely or not at all.

---

## Layout

```
app/
  api/          JSON API under /api
  web/          server-rendered pages
  wopi/         the Collabora contract
  services/     business logic - no framework types, so it is reusable
  models/       SQLAlchemy models
  diffing/      per-format structural diff engines
  merging/      three-way merge
  storage/      content-addressed blobs, file types, path handling
migrations/     Alembic
scripts/        run and restart, for Windows and Linux
tests/          unit, API, and real-browser tests
```

The service layer is deliberately free of FastAPI types: the API, the web UI and
the WOPI host are three presentations of one system, not three implementations.

---

## Testing

Roughly 470 tests. The parts worth knowing about:

- **Real browser tests** (`tests/test_browser_ui.py`) drive headless Chrome and
  fail on any uncaught JavaScript error. The HTTP-level tests never run
  JavaScript, and two broken-button bugs reached users through that gap.
- **The migration tests** run against a copy of a real database, including one
  created before migrations existed.
- **Script tests** check the shell scripts parse, are ASCII, and have shebangs.
  A `.ps1` with a UTF-8 em dash fails to parse on Windows PowerShell, reporting
  the error dozens of lines from the cause.
