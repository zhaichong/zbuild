param(
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$PyVersion = '3.11.9',
    [switch]$Force
)
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runtime = "$root\runtime\python"
$id = "$PID-$([guid]::NewGuid())"
$temp = Join-Path $env:TEMP "zbuild-$id"
# Keep the final rename on the same volume, even when TEMP is on C:.
$stage = "$runtime.stage-$id"
$backup = "$runtime.old-$id"

function Get-Download($Uri, $File) {
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest -Uri $Uri -OutFile $File -UseBasicParsing -TimeoutSec 90
            if (!(Get-Item -LiteralPath $File).Length) { throw 'Empty download' }
            if ($File.EndsWith('.zip')) {
                Add-Type -AssemblyName System.IO.Compression.FileSystem
                $zip = [IO.Compression.ZipFile]::OpenRead($File)
                try {
                    if (!$zip.GetEntry('python.exe').Length) { throw 'Missing python.exe' }
                } finally { $zip.Dispose() }
            } else {
                if (!(Select-String -LiteralPath $File -Pattern '^def (main|bootstrap)\(' -Quiet)) {
                    throw 'Unexpected get-pip.py content'
                }
                & "$stage\python.exe" -m py_compile $File
                if ($LASTEXITCODE) { throw 'Invalid get-pip.py syntax' }
            }
            return
        } catch {
            if ($attempt -eq 3) { throw "Download failed ($Uri): $_" }
            Write-Warning "Retrying $Uri after $_"
            Start-Sleep -Seconds (2 * $attempt)
        }
    }
}

# Read the actual project requirements with Python 3.11+ tomllib.
$readSpecs = "import sys,tomllib; print(*tomllib.load(open(sys.argv[1],'rb'))['project']['dependencies'],sep='\n')"
$verify = @"
import sys, importlib.util
from importlib.metadata import version
from pip._vendor.packaging.requirements import Requirement
for spec in map(Requirement, sys.argv[1:]):
    if not spec.specifier.contains(version(spec.name)) or not importlib.util.find_spec(spec.name):
        sys.exit('Missing or incompatible dependency: ' + str(spec))
"@

try {
    $exe = "$runtime\python.exe"
    if (!$Force -and (Test-Path -LiteralPath $exe -PathType Leaf)) {
        $specs = & $exe -B -c $readSpecs "$root\pyproject.toml"
        if (!$LASTEXITCODE -and $specs) {
            & $exe -B -c $verify @specs
            if (!$LASTEXITCODE) {
                Write-Host 'Python runtime dependencies are current.'
                exit 0
            }
        }
    }

    [IO.Directory]::CreateDirectory($temp) | Out-Null
    [IO.Directory]::CreateDirectory($stage) | Out-Null
    Get-Download "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip" "$temp\python.zip"
    Expand-Archive -LiteralPath "$temp\python.zip" -DestinationPath $stage
    $exe = "$stage\python.exe"
    if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Missing staged Python' }
    $pth = Get-ChildItem -LiteralPath $stage -Filter 'python*._pth' -File
    if (!$pth) { throw 'Missing embedded Python path configuration' }
    foreach ($file in $pth) {
        $content = Get-Content -LiteralPath $file.FullName -Raw -Encoding Ascii
        Set-Content -LiteralPath $file.FullName -Value ($content -replace '#import site','import site') -Encoding Ascii -NoNewline
    }
    $specs = & $exe -B -c $readSpecs "$root\pyproject.toml"
    if ($LASTEXITCODE -or !$specs) { throw 'Cannot read project dependencies with staged Python (requires 3.11+)' }
    Get-Download 'https://bootstrap.pypa.io/get-pip.py' "$temp\get-pip.py"
    & $exe "$temp\get-pip.py" --no-warn-script-location
    if ($LASTEXITCODE) { throw 'pip bootstrap failed' }
    & $exe -m pip install --no-warn-script-location @specs
    if ($LASTEXITCODE) { throw 'pip install failed' }
    & $exe -B -c $verify @specs
    if ($LASTEXITCODE) { throw 'Dependency version verification failed' }
    & $exe -B -c 'import aiohttp, openpyxl, paramiko, pymysql'
    if ($LASTEXITCODE) { throw 'Dependency import failed' }

    if (Test-Path -LiteralPath $runtime) { [IO.Directory]::Move($runtime, $backup) }
    try { [IO.Directory]::Move($stage, $runtime) }
    catch {
        if (Test-Path -LiteralPath $backup) { [IO.Directory]::Move($backup, $runtime) }
        throw
    }
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Recurse -Force }
    Write-Host "Python ready at $runtime"
} catch {
    Write-Host "Runtime setup failed: $_" -ForegroundColor Red
    exit 1
} finally {
    foreach ($path in @($temp, $stage)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
    }
}
