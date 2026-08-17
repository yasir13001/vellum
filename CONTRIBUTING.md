# Contributing

Thanks for looking. Bug reports are as welcome as patches — this is a young
project and the sharp edges are mostly still undiscovered.

## Getting set up

```bash
git clone https://github.com/yasir13001/vellum.git
cd vellum
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"     # .venv\Scripts\ on Windows
cp .env.example .env                            # set COLLAB_SECRET_KEY
```

Run the tests:

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check app tests migrations
```

The full suite takes about ten minutes, most of it Argon2 password hashing and
real-browser tests. While iterating, run the file you are working on.

Browser tests are skipped automatically when no Chrome, Chromium or Edge is
installed. Set `COLLAB_TEST_BROWSER` to point at a specific binary.

Editing tests need Docker for the Collabora container. Everything else does not.

## Running it

```bash
./scripts/run-dev.sh            # ./scripts/run-dev.ps1 on Windows
./scripts/restart.sh            # stop cleanly and start again
```

Pass `NO_EDITING=1` / `-NoEditing` to skip Collabora.

## What a good change looks like

**Tests that would have caught the bug.** A fix without one is an invitation to
make the same mistake again. If the bug was only visible in a browser, the test
belongs in `tests/test_browser_ui.py`.

**Comments that explain why, not what.** The code says what it does. Comments
here are for the reasoning that is expensive to rediscover — why a WOPI token is
not a session token, why blobs are written before commits, why an empty
structural diff is kept rather than dropped. If a decision took an hour to reach,
write down what you learned.

**Commit messages that survive.** Say what changed, what it fixes, and what you
decided against. The git log is the project's design record.

**Small changes over large ones.** A pull request that does one thing gets
reviewed; one that does five gets postponed.

## Things to be careful with

- **Migrations.** Generate with `alembic revision --autogenerate`, then read the
  result — Alembic guesses badly at column renames. Test the downgrade too.
- **Anything touching the blob store or commit writes.** These hold the only
  copy of a user's work. Order matters; see `docs/architecture.md`.
- **`.ps1` files must be pure ASCII.** Windows PowerShell 5.1 reads them in the
  system codepage, where a UTF-8 em dash becomes a smart quote and silently
  breaks string parsing. A test enforces this.
- **The three URLs** in the Collabora configuration are three different network
  paths. If you find yourself setting them all to the same value in a test, that
  test cannot catch the class of bug they exist to prevent.

## Reporting a bug

Include what you did, what happened, and what you expected. For editing
problems, `curl http://your-server:8000/wopi/status` and
`docker logs collabora --tail 50` answer most questions immediately.

Please do not report security issues in a public issue — see
[SECURITY.md](SECURITY.md).

## Code of conduct

Be decent. Assume good faith, disagree about the work rather than the person,
and take corrections gracefully — including from people who know less than you.
