<#
.SYNOPSIS
    Free the server port and start Collaborator again.

.DESCRIPTION
    Stops whatever is listening on the port, waits until the port is genuinely
    free, then hands over to run-dev.ps1. Use this rather than restarting by
    hand: uvicorn's reloader runs as a parent and a child, and killing only the
    one holding the socket leaves the other to respawn it a moment later.

    Every switch except -KillOnly is passed straight through to run-dev.ps1.

.PARAMETER KillOnly
    Stop the server and exit, without starting it again.

.EXAMPLE
    .\scripts\restart.ps1
    .\scripts\restart.ps1 -Port 8000 -ServerHost 192.168.10.6
    .\scripts\restart.ps1 -KillOnly
#>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [int]$CollaboraPort = 9980,
    [string]$ServerHost,
    [switch]$NoEditing,
    [switch]$NoReload,
    [switch]$KillOnly
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Get-PortHolders([int]$WantedPort) {
    # Two sources, because neither alone is enough. The socket table misses a
    # reloader parent that does not hold the listener itself, and it can keep
    # showing a dead process for a while after it exits.
    $ids = @()
    $connections = Get-NetTCPConnection -LocalPort $WantedPort -State Listen -ErrorAction SilentlyContinue
    foreach ($connection in $connections) { $ids += $connection.OwningProcess }

    $pattern = "*uvicorn*app.main*"
    $processes = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue
    foreach ($process in $processes) {
        if ($process.CommandLine -like $pattern) { $ids += $process.ProcessId }
    }
    return $ids | Sort-Object -Unique | Where-Object { $_ -and $_ -ne 0 }
}

function Get-Descendants([int]$ParentId) {
    # Children first, so a reloader parent cannot respawn one while we work.
    $found = @()
    $children = Get-CimInstance Win32_Process -Filter "ParentProcessId=$ParentId" -ErrorAction SilentlyContinue
    foreach ($child in $children) {
        $found += Get-Descendants $child.ProcessId
        $found += $child.ProcessId
    }
    return $found
}

function Stop-Tree([int]$ProcessId) {
    # Stop-Process rather than taskkill: taskkill reports an already-exited
    # child on stderr, and with ErrorActionPreference=Stop PowerShell turns that
    # into a terminating error that kills this script mid-restart.
    foreach ($id in (Get-Descendants $ProcessId)) {
        Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    }
    Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
}

function Test-PortFree([int]$WantedPort) {
    # Binding is the only honest test. A stale LISTENING row for a process that
    # has already exited will otherwise look like the port is still taken.
    try {
        $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $WantedPort)
        $listener.Start()
        $listener.Stop()
        return $true
    } catch {
        return $false
    }
}

Write-Host "Freeing port $Port..." -ForegroundColor Cyan
$holders = Get-PortHolders $Port

if (-not $holders) {
    Write-Host "  nothing was running." -ForegroundColor DarkGray
} else {
    foreach ($holder in $holders) {
        $name = (Get-Process -Id $holder -ErrorAction SilentlyContinue).ProcessName
        if (-not $name) { $name = "already gone" }
        Write-Host "  stopping pid $holder ($name)" -ForegroundColor DarkGray
        Stop-Tree $holder
    }
}

foreach ($attempt in 1..20) {
    if (Test-PortFree $Port) { break }
    Start-Sleep -Milliseconds 500
}

if (-not (Test-PortFree $Port)) {
    $stragglers = Get-PortHolders $Port
    throw "Port $Port is still held (pids: $($stragglers -join ', ')). Stop it by hand and retry."
}
Write-Host "  port $Port is free." -ForegroundColor Green

if ($KillOnly) {
    Write-Host "Stopped. Not restarting (-KillOnly)." -ForegroundColor Yellow
    return
}

Write-Host ""
$forward = @{ Port = $Port; CollaboraPort = $CollaboraPort }
if ($ServerHost) { $forward.ServerHost = $ServerHost }
if ($NoEditing) { $forward.NoEditing = $true }
if ($NoReload) { $forward.NoReload = $true }

& (Join-Path $PSScriptRoot "run-dev.ps1") @forward
