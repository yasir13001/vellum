# Deployment

Vellum runs on one machine on your network. Everyone else uses a browser.

There are two pieces, and it matters that they are separate:

| | What it does |
|---|---|
| **Vellum** | Accounts, storage, history, branching, merging. Serves the web UI. |
| **Collabora CODE** | Renders and edits the documents, in a container. |

Vellum does not render documents itself. Without Collabora you still get
versioning, diffs, merges and download/upload — you just cannot edit in the
browser.

---

## Before you start

- **Docker**, if you want in-browser editing. Not needed otherwise.
- **Python 3.11+**, unless you run everything in containers.
- **A fixed address for the server.** This is the one thing people get wrong.
  See [Give the server a fixed address](#give-the-server-a-fixed-address).
- **RAM.** Collabora idles around 0.5 GB and wants 1–2 GB with documents open.
  On a machine with 8 GB total, running a browser and Office alongside it, it
  will be tight — see [Memory](#memory).

---

## Option 1: Docker Compose (recommended)

Everything, including Postgres, in one command.

```bash
export SERVER_HOST=192.168.1.50     # the address BROWSERS will use
export COLLAB_SECRET_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(48))")
export POSTGRES_PASSWORD=$(python -c "import secrets;print(secrets.token_urlsafe(24))")
docker compose up -d
```

```powershell
$env:SERVER_HOST = "192.168.1.50"
$env:COLLAB_SECRET_KEY = python -c "import secrets;print(secrets.token_urlsafe(48))"
$env:POSTGRES_PASSWORD = python -c "import secrets;print(secrets.token_urlsafe(24))"
docker compose up -d
```

Open `http://192.168.1.50:8000`. The first account to register becomes the
administrator; everyone after that waits for approval.

`SERVER_HOST` must **not** be `localhost` or `127.0.0.1` unless you are the only
user and never open it from another machine. It is baked into the URLs handed to
browsers and to Collabora.

## Option 2: Run it directly

For development, or when you would rather not containerise the app itself.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
copy .env.example .env          # then set COLLAB_SECRET_KEY inside it
.\scripts\run-dev.ps1
```

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp .env.example .env            # then set COLLAB_SECRET_KEY inside it
./scripts/run-dev.sh
```

The script starts the Collabora container, waits for it, works out this
machine's LAN address, sets all three URLs consistently, and binds the server to
`0.0.0.0` so other machines can reach it. Pass `-NoEditing` / `NO_EDITING=1` to
skip Collabora entirely.

To restart cleanly — this stops the whole process tree, which matters because
uvicorn's reloader runs as a parent and a child:

```powershell
.\scripts\restart.ps1
.\scripts\restart.ps1 -KillOnly
```

---

## Give the server a fixed address

If the server's address changes, every bookmark breaks and Collabora stops
trusting it. DHCP will change it eventually.

**Preferred: a reservation on your router.** Find the DHCP reservation table,
bind the server's MAC address to a fixed IP. The router then never hands that
address to anything else.

```powershell
Get-NetAdapter -Name "Ethernet" | Select-Object MacAddress
```

**Alternative: a static address on the machine.** Works without router access,
but pick an address **outside** the router's DHCP pool or two devices will
eventually claim it.

```powershell
# Administrator PowerShell
New-NetIPAddress -InterfaceAlias "Ethernet" -IPAddress 192.168.1.50 `
    -PrefixLength 24 -DefaultGateway 192.168.1.1
Set-DnsClientServerAddress -InterfaceAlias "Ethernet" -ServerAddresses 192.168.1.1
```

To undo: `Set-NetIPInterface -InterfaceAlias "Ethernet" -Dhcp Enabled`.

After the address changes, restart so Collabora is rebuilt to trust the new one.
The scripts detect the mismatch and recreate the container for you.

---

## The three URLs

Almost every editing problem is one of these being wrong. They are three
different network paths, and only on a single-machine setup do they coincide.

| Setting | Who has to reach it | Never |
|---|---|---|
| `COLLAB_COLLABORA_PUBLIC_URL` | the **browser**, loading the editor | an address only the server can resolve |
| `COLLAB_COLLABORA_INTERNAL_URL` | **Vellum**, fetching discovery | — |
| `COLLAB_WOPI_HOST_URL` | **Collabora**, calling back | `localhost` — inside the container that is the container |

`/wopi/status` reports what is configured and warns about a loopback callback:

```bash
curl http://192.168.1.50:8000/wopi/status
```

---

## Serving over HTTPS

Browsers restrict features on plain HTTP, and passwords cross the network in the
clear without it. On a LAN with no public DNS, use a reverse proxy with a
self-signed or internal CA certificate, and set the three URLs to `https://`.

Vellum trusts `X-Forwarded-*` headers (the entrypoint runs uvicorn with
`--proxy-headers`), so put the proxy in front and leave the app on HTTP behind
it.

---

## Backups

This is the only copy of your users' work. Two things must be backed up
**together**, or a restore produces history pointing at bytes that do not exist:

1. the database, and
2. the blob store (`COLLAB_STORAGE_DIR`, default `./storage`).

```bash
# SQLite - .backup is safe on a live database; copying the file is not
sqlite3 collaborator.db ".backup '/backups/vellum-$(date +%F).db'"
rsync -a storage/ /backups/storage/

# Postgres
pg_dump -U collab collaborator | gzip > /backups/vellum-$(date +%F).sql.gz
rsync -a /var/lib/docker/volumes/collaborator_storage/_data/ /backups/storage/
```

Blobs are content-addressed and never rewritten, so the blob store only ever
grows — an incremental `rsync` stays cheap. Restore the blob store **first**,
then the database.

Test a restore before you need one. A backup you have never restored is a guess.

---

## Upgrading

```bash
git pull
docker compose build app && docker compose up -d    # containers
# or, running directly:
.venv/bin/python -m pip install -e ".[dev]"
```

Migrations run automatically at startup. A SQLite database created before
migrations existed is adopted by matching its schema to the right revision, so
upgrading an early installation does not lose anything — but take a backup
first anyway.

---

## Memory

Collabora is a full LibreOffice per open document. If the editor hangs at
"Connecting… 0%" and `docker logs collabora` shows `ForKit not responsive` or a
child `killed`, the machine is out of memory rather than misconfigured.

On Docker Desktop, WSL2 takes up to half the RAM by default and does not give it
back. `%UserProfile%\.wslconfig`:

```ini
[wsl2]
memory=3GB
autoMemoryReclaim=gradual
swap=4GB
```

`autoMemoryReclaim` is the one that matters — measured on an 8 GB machine it
returned about 1 GB to Windows within five minutes of a document being closed.
Apply with `wsl --shutdown`.

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| Editor: "refused to connect" | `COLLAB_COLLABORA_PUBLIC_URL` is an address this browser cannot reach. From another machine, `127.0.0.1` means *that* machine. |
| Editor: "Unauthorized WOPI host" | `COLLAB_WOPI_HOST_URL` is loopback, or does not match Collabora's `aliasgroup1`. Inside the container, loopback is the container. |
| Editor hangs at "Connecting… 0%" | Collabora needs `CAP_SYS_ADMIN` to build a jail per document. Check `docker logs collabora \| grep coolmount`. Otherwise, memory. |
| A feature you know exists returns 404 | The server is running code from before it existed. Restart. `scripts/run-dev` watches `app/` and reloads. |
| Only some machines can reach it | The server is bound to loopback. It must bind `0.0.0.0`. |
