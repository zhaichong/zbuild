[CmdletBinding()]
param(
    [string]$HostAddress = '0.0.0.0',
    [ValidateRange(1, 65535)]
    [int]$Port = 8000,
    [switch]$SkipPull,
    [switch]$NoStart,
    [switch]$Force,
    [switch]$Verify
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot

function Invoke-Step($Command, [string[]]$Arguments) {
    Write-Host "Running $Command $Arguments"
    & $Command @Arguments
    if ($LASTEXITCODE) { throw "$Command $Arguments failed (exit $LASTEXITCODE)" }
}

function Publish-Frontend {
    $id = [guid]::NewGuid()
    $stage = "$root\tmp\dist-$id"
    $backup = "$root\tmp\previous-$id"
    $dist = "$root\dist"
    if ((Get-Item -LiteralPath $dist -Force -ErrorAction SilentlyContinue).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to replace linked directory: $dist"
    }
    try {
        Invoke-Step npm.cmd @('run','build','--','--outDir',$stage)
        if (!(Test-Path -LiteralPath "$stage\index.html" -PathType Leaf)) { throw 'Build produced no index.html' }
        if (Test-Path -LiteralPath $dist) { [IO.Directory]::Move($dist, $backup) }
        try { [IO.Directory]::Move($stage, $dist) }
        catch {
            if (Test-Path -LiteralPath $backup) { [IO.Directory]::Move($backup, $dist) }
            throw
        }
        if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Recurse -Force }
    } finally {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    }
}

function Start-WebService {
    $address = [Net.Dns]::GetHostAddresses($HostAddress)[0]
    $listener = [Net.Sockets.TcpListener]::new($address, $Port)
    try {
        $listener.ExclusiveAddressUse = $true
        $listener.Start()
    } catch { throw "TCP port $Port is in use or unavailable on $HostAddress. $_" }
    finally { $listener.Stop() }

    $probe = switch ($address.ToString()) {
        '0.0.0.0' { '127.0.0.1' }
        '::' { '::1' }
        default { $address.ToString() }
    }
    $url = [UriBuilder]::new('http', $probe, $Port, '/api/health').Uri
    # Start-Process -PassThru can lose ExitCode on Windows PowerShell 5.1.
    $info = [Diagnostics.ProcessStartInfo]::new($python, "scripts/start_web.py --host $HostAddress --port $Port")
    $info.UseShellExecute = $false
    $info.WorkingDirectory = (Get-Location).Path
    $server = [Diagnostics.Process]::Start($info)
    try {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $ready = $false
        while ($timer.Elapsed.TotalSeconds -lt 30) {
            if ($server.HasExited) { throw "Server exited before readiness (exit $($server.ExitCode), $url)" }
            try {
                $response = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2 -MaximumRedirection 0
                $status = ($response.Content | ConvertFrom-Json).status
                if ($response.StatusCode -eq 200 -and $status -eq 'ok') {
                    $ready = $true
                    break
                }
                $reason = "HTTP $($response.StatusCode), status=$status"
            } catch { $reason = $_.Exception.Message }
            Start-Sleep -Milliseconds 300
        }
        if (!$ready) { throw "Readiness timeout at $url after 30 seconds. $reason" }
        Write-Host "Ready: $url (PID $($server.Id)). Press Ctrl+C to stop."
        while (!$server.WaitForExit(500)) { }
        if ($server.ExitCode -ne 0) { throw "Server stopped (exit $($server.ExitCode))" }
    } finally {
        if (!$server.HasExited) { $server.Kill() }
        $server.Dispose()
    }
}

Push-Location -LiteralPath $root
try {
    if (!(Test-Path -LiteralPath "$root\.git")) { throw 'Expected a Git worktree.' }
    if (!$SkipPull) {
        $changes = & git status --porcelain
        if ($LASTEXITCODE) { throw 'Cannot read Git working tree status.' }
        if ($changes) { throw 'Uncommitted local changes detected. Refusing to pull.' }
        Invoke-Step git @('pull','--ff-only')
    }

    $launcher = "$root\runtime\python\python.exe"
    if (!(Test-Path -LiteralPath $launcher -PathType Leaf)) {
        $launcher = (Get-Command py.exe,python.exe -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1).Source
        if (!$launcher) { throw 'Python not found. Run tools\setup_runtime.ps1 or install Python.' }
    }
    # Track the interpreter, not the py launcher, and supervise the actual child.
    $python = & $launcher -c 'import sys; print(sys.executable)'
    if ($LASTEXITCODE -or !$python) { throw "Cannot run Python: $launcher" }
    $hashes = @{
        python = $python
        project = (Get-FileHash -LiteralPath "$root\pyproject.toml" -Algorithm SHA256).Hash
        lock = (Get-FileHash -LiteralPath "$root\package-lock.json" -Algorithm SHA256).Hash
    }
    $stamp = "$root\.zbuild-data\deploy-hashes.json"
    $previous = $null
    if (Test-Path -LiteralPath $stamp) {
        try { $previous = Get-Content -LiteralPath $stamp -Raw -Encoding UTF8 | ConvertFrom-Json }
        catch { Write-Warning 'Invalid deployment stamp. Reinstalling dependencies.' }
    }
    # A failed forced reinstall must not leave a valid-looking old stamp.
    if ($Force -and (Test-Path -LiteralPath $stamp)) { Remove-Item -LiteralPath $stamp }
    if ($Force -or $previous.project -ne $hashes.project -or $previous.python -ne $python) {
        Invoke-Step $python @('-m','pip','install','-e','.')
    } else { Write-Host 'Skipping pip install (unchanged pyproject.toml).' }
    $installed = (Test-Path -LiteralPath "$root\node_modules" -PathType Container) -and
        (Test-Path -LiteralPath "$root\node_modules\.bin\vite.cmd" -PathType Leaf)
    if ($Force -or $previous.lock -ne $hashes.lock -or !$installed) {
        Invoke-Step npm.cmd @('ci')
    } else { Write-Host 'Skipping npm ci (unchanged package-lock.json).' }
    [IO.Directory]::CreateDirectory("$root\.zbuild-data") | Out-Null
    $hashes | ConvertTo-Json | Set-Content -LiteralPath $stamp -Encoding UTF8
    if ($Verify) { Invoke-Step npm.cmd @('run','typecheck') }
    Publish-Frontend
    if (!$NoStart) { Start-WebService }
} finally {
    Pop-Location
}
