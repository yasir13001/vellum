<#
.SYNOPSIS
    Start Collaborator with in-browser editing on Windows.

.DESCRIPTION
    Collabora is a SEPARATE server. This app embeds it in an iframe, so nothing
    will render in the editor unless the Collabora container is running and the
    browser can reach it. This script starts both and prints the URL to open.

.PARAMETER ServerHost
    The address BROWSERS will use to reach this machine. Defaults to the LAN IP
    so other computers can connect; pass 127.0.0.1 to keep it local-only.

.EXAMPLE
    .\scripts\run-dev.ps1
    .\scripts\run-dev.ps1 -ServerHost 192.168.1.50
    .\scripts\run-dev.ps1 -NoEditing
#>
[CmdletBinding()]
param(
    [string]$ServerHost,
    [int]$Port = 8000,
    [int]$CollaboraPort = 9980,
    [switch]$NoEditing,
    [switch]$NoReload
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Test-Docker {
    <#
      Whether the Docker daemon is answering.

      Windows PowerShell 5.1 wraps a native command's stderr in an ErrorRecord,
      which $ErrorActionPreference = "Stop" turns into a terminating error. So a
      stopped Docker produced a wall of PowerShell internals instead of the
      actionable message below. Only the exit code is meaningful here.
    #>
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & docker info 2>&1 | Out-Null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Get-LanAddress {
    <#
      The address other machines on the LAN can reach.

      Picked from the interface that owns the default route. Virtual switches
      created by WSL, Hyper-V and Docker also carry ordinary-looking private
      addresses - this machine has 172.26.160.1 on vEthernet (WSL) - but nothing
      outside this PC can reach them. Choosing one of those would configure the
      whole system with an address that works locally and fails for every
      colleague, which is the failure this function exists to prevent.
    #>
    $routed = Get-NetIPConfiguration -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPv4DefaultGateway -and
            $_.IPv4Address -and
            $_.NetAdapter.Status -eq "Up"
        } | Select-Object -First 1
    if ($routed) { return $routed.IPv4Address[0].IPAddress }

    # No default route (an isolated LAN with no gateway). Fall back to a
    # physical adapter, still skipping the virtual switches.
    $physical = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notlike "127.*" -and
            $_.IPAddress -notlike "169.254.*" -and
            $_.InterfaceAlias -notmatch "vEthernet|WSL|Hyper-V|Loopback|Docker"
        } | Sort-Object -Property SkipAsSource
    if ($physical) { return $physical[0].IPAddress }

    return "127.0.0.1"
}

if (-not $ServerHost) { $ServerHost = Get-LanAddress }

$python = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "No virtualenv found. Run: python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -e `".[dev]`""
}

# Keep this file pure ASCII. Windows PowerShell 5.1 reads .ps1 as the system
# ANSI codepage unless there is a BOM, so a UTF-8 em dash decodes into a smart
# quote, which PowerShell accepts as a string delimiter - two of those and the
# whole script fails to parse with errors pointing at the wrong line.
#
# The app reads .env itself, so a key defined there is perfectly valid - only
# complain when there is no key in either place.
$hasKeyInEnvFile = (Test-Path ".env") -and
    ((Get-Content ".env" -ErrorAction SilentlyContinue) -match '^\s*COLLAB_SECRET_KEY\s*=\s*\S')
if (-not $env:COLLAB_SECRET_KEY -and -not $hasKeyInEnvFile) {
    Write-Host "No COLLAB_SECRET_KEY found in the environment or .env." -ForegroundColor Yellow
    Write-Host "Generate one with:" -ForegroundColor Yellow
    Write-Host "  `$env:COLLAB_SECRET_KEY = python -c `"import secrets;print(secrets.token_urlsafe(48))`"" -ForegroundColor Yellow
    throw "COLLAB_SECRET_KEY is not set."
}

if (-not $NoEditing) {
    Write-Host "Checking Collabora..." -ForegroundColor Cyan
    if (-not (Test-Docker)) {
        Write-Host ""
        Write-Host "Docker is not running, so the editor cannot start." -ForegroundColor Yellow
        Write-Host "  Start Docker Desktop and run this again, or" -ForegroundColor Yellow
        Write-Host "  run without in-browser editing:  .\scripts\run-dev.ps1 -NoEditing" -ForegroundColor Yellow
        Write-Host ""
        exit 1
    }

    # Collabora runs in a container, where 127.0.0.1 is the container itself.
    # The callback address must therefore be one the CONTAINER can route to, and
    # it is a different question from the address the browser uses. When serving
    # on loopback we hand Collabora the Docker host alias instead; otherwise the
    # LAN address works from both sides.
    $loopback = @("127.0.0.1", "localhost", "::1")
    if ($loopback -contains $ServerHost) {
        $WopiHostName = "host.docker.internal"
    } else {
        $WopiHostName = $ServerHost
    }
    # Collabora only accepts WOPI requests from hosts named here, so this must
    # match COLLAB_WOPI_HOST_URL exactly.
    $wantAlias = "http://${WopiHostName}:${Port}"
    $existing = docker ps -a --filter "name=^collabora$" --format "{{.Status}}"

    if ($existing) {
        # Collabora only accepts WOPI requests from hosts named in aliasgroup1,
        # which is baked in at container creation. Reusing a container built for
        # a different address silently rejects every request from this server.
        $currentAlias = (docker inspect collabora --format '{{range .Config.Env}}{{println .}}{{end}}' |
            Select-String '^aliasgroup1=') -replace '^aliasgroup1=', ''
        if ($currentAlias -and $currentAlias.Trim() -ne $wantAlias) {
            Write-Host "  existing container trusts '$($currentAlias.Trim())' but this server is '$wantAlias' - recreating it..." -ForegroundColor Yellow
            docker rm -f collabora | Out-Null
            $existing = $null
        }
    }

    if (-not $existing) {
        Write-Host "  starting the Collabora container..." -ForegroundColor Cyan
        # SYS_ADMIN is required: Collabora bind-mounts a jail per open document,
        # and without it the editor hangs on "Connecting... 0%" forever.
        docker run -d --name collabora `
            -p "${CollaboraPort}:9980" `
            --add-host=host.docker.internal:host-gateway `
            --cap-add MKNOD --cap-add SYS_ADMIN `
            -e "aliasgroup1=$wantAlias" `
            -e "extra_params=--o:ssl.enable=false --o:ssl.termination=false" `
            -e "DONT_GEN_SSL_CERT=true" `
            collabora/code:latest | Out-Null
    } elseif ($existing -notlike "Up*") {
        Write-Host "  restarting the existing container..." -ForegroundColor Cyan
        docker start collabora | Out-Null
    } else {
        Write-Host "  already running." -ForegroundColor DarkGray
    }

    Write-Host "  waiting for it to accept connections (first start takes a minute)..." -NoNewline
    $ready = $false
    # 5 minutes. A cold Collabora unpacks its LibreOffice runtime, and on a
    # memory-tight machine ForKit has been seen unresponsive for over three
    # minutes before recovering. Timing out early leaves the app unstarted for
    # a container that was going to be fine.
    foreach ($i in 1..100) {
        try {
            $r = Invoke-WebRequest "http://127.0.0.1:$CollaboraPort/hosting/discovery" `
                    -TimeoutSec 4 -UseBasicParsing
            if ($r.StatusCode -eq 200) { $ready = $true; break }
        } catch { Start-Sleep -Seconds 3; Write-Host "." -NoNewline }
    }
    Write-Host ""
    if (-not $ready) { throw "Collabora did not become ready. Check: docker logs collabora" }
    Write-Host "  ready." -ForegroundColor Green

    # PUBLIC is what the browser loads; WOPI_HOST is what Collabora calls back.
    # Neither may be localhost unless everything runs on this one machine.
    $env:COLLAB_COLLABORA_PUBLIC_URL = "http://${ServerHost}:${CollaboraPort}"
    $env:COLLAB_COLLABORA_INTERNAL_URL = "http://127.0.0.1:${CollaboraPort}"
    $env:COLLAB_WOPI_HOST_URL = $wantAlias
} else {
    Write-Host "Editing disabled: the editor page will say so." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "  Open:  http://${ServerHost}:${Port}" -ForegroundColor Green
if (-not $NoEditing) {
    Write-Host "  Editor at http://${ServerHost}:${CollaboraPort} (must be reachable from your browser)" -ForegroundColor DarkGray
    Write-Host "  Collabora calls back to $wantAlias (must be reachable from the container)" -ForegroundColor DarkGray
}
Write-Host ""

# 0.0.0.0 so other machines on the LAN can reach it; binding to 127.0.0.1 would
# make the server invisible to everyone but this computer.
$uvicornArgs = @("-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", $Port)

if (-not $NoReload) {
    # Pick up code changes without a restart. Without this a long-running server
    # quietly serves whatever it was started with, and a feature added since
    # looks broken - a new route answers 404 rather than doing nothing visible.
    #
    # Scoped to app/ deliberately: watching the working directory would also
    # watch the SQLite database and the blob store, so every commit a user makes
    # would restart the server underneath them.
    $uvicornArgs += @("--reload", "--reload-dir", "app")
    Write-Host "  Watching app/ for changes (pass -NoReload to disable)" -ForegroundColor DarkGray
    Write-Host ""
}

& $python @uvicornArgs
