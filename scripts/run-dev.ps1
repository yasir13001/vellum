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
    [switch]$NoEditing
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Get-LanAddress {
    $candidates = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notlike "127.*" -and
            $_.IPAddress -notlike "169.254.*" -and
            $_.PrefixOrigin -ne "WellKnown"
        } | Sort-Object -Property SkipAsSource
    if ($candidates) { return $candidates[0].IPAddress }
    return "127.0.0.1"
}

if (-not $ServerHost) { $ServerHost = Get-LanAddress }

$python = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "No virtualenv found. Run: python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -e `".[dev]`""
}

if (-not $env:COLLAB_SECRET_KEY) {
    throw "COLLAB_SECRET_KEY is not set. Put it in .env, or: `$env:COLLAB_SECRET_KEY = '<48+ random chars>'"
}

if (-not $NoEditing) {
    Write-Host "Checking Collabora..." -ForegroundColor Cyan
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { throw "Docker is not running. Start Docker Desktop, or pass -NoEditing." }

    $existing = docker ps -a --filter "name=^collabora$" --format "{{.Status}}"
    if (-not $existing) {
        Write-Host "  starting the Collabora container..." -ForegroundColor Cyan
        # SYS_ADMIN is required: Collabora bind-mounts a jail per open document,
        # and without it the editor hangs on "Connecting... 0%" forever.
        docker run -d --name collabora `
            -p "${CollaboraPort}:9980" `
            --add-host=host.docker.internal:host-gateway `
            --cap-add MKNOD --cap-add SYS_ADMIN `
            -e "aliasgroup1=http://${ServerHost}:${Port}" `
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
    foreach ($i in 1..60) {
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
    $env:COLLAB_WOPI_HOST_URL = "http://${ServerHost}:${Port}"
} else {
    Write-Host "Editing disabled: the editor page will say so." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "  Open:  http://${ServerHost}:${Port}" -ForegroundColor Green
if (-not $NoEditing) {
    Write-Host "  Editor at http://${ServerHost}:${CollaboraPort} (must be reachable from your browser)" -ForegroundColor DarkGray
}
Write-Host ""

# 0.0.0.0 so other machines on the LAN can reach it; binding to 127.0.0.1 would
# make the server invisible to everyone but this computer.
& $python -m uvicorn app.main:app --host 0.0.0.0 --port $Port
