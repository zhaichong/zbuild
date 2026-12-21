# Publish a new self-contained Windows folder only after all checks pass.
param(
    [string]$OutputDir,
    [string]$GitSource,
    [string]$SvnSource,
    [switch]$SkipBuild,
    [switch]$SkipRuntimeSetup
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (!$OutputDir) { $OutputDir = "$root\release\zbuild-web-server-$(Get-Date -Format yyyyMMdd-HHmmss)" }
$OutputDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir).TrimEnd('\')
if (Test-Path -LiteralPath $OutputDir) { throw "Output directory already exists: $OutputDir" }

function Find-Installation($Name, $Source, $RelativeExe, $Defaults) {
    $command = Get-Command "$Name.exe" -CommandType Application -ErrorAction SilentlyContinue
    $candidates = @($Source)
    if ($command) { $candidates += $command.Path | Split-Path | Split-Path }
    foreach ($path in ($candidates + $Defaults)) {
        if ($path -and (Test-Path -LiteralPath "$path\$RelativeExe" -PathType Leaf)) {
            return (Get-Item -LiteralPath $path).FullName
        }
    }
    throw "Cannot locate $Name. Specify -$($Name)Source containing $RelativeExe."
}

function Copy-Tree($Source, $Destination, $Exclude = @()) {
    $options = @('/MIR','/MT:16','/XJ','/R:2','/W:1','/NFL','/NDL','/NP','/NJH','/NJS')
    if ($Source -ne "$root\dist") {
        $options += @('/XD','__pycache__','.pytest_cache','.git','.zbuild-data') + $Exclude
        $options += @('/XF','*.pyc','*.pyo','*.tmp','*.log','*.bak','__editable__*','.env*','ssh_known_hosts','tool-config.json','build-history.json')
    }
    & robocopy.exe $Source $Destination @options
    if ($LASTEXITCODE -lt 0 -or $LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE): $Source" }
}

$GitSource = Find-Installation Git $GitSource 'cmd\git.exe' @("$env:ProgramFiles\Git","$env:LOCALAPPDATA\Programs\Git",'D:\application\Git')
$SvnSource = Find-Installation Svn $SvnSource 'bin\svn.exe' @("$env:ProgramFiles\SlikSvn","$env:ProgramFiles\TortoiseSVN",'D:\application\SlikSvn')
foreach ($source in @("$root\dist", "$root\scripts", "$root\references", "$root\runtime", $GitSource, $SvnSource)) {
    if ($OutputDir.StartsWith("$source\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "Output cannot be inside a source directory: $source"
    }
}

Push-Location -LiteralPath $root
$stage = "$OutputDir.stage-$([guid]::NewGuid())"
$oldResources = $env:ZBUILD_RESOURCES_DIR
$oldData = $env:ZBUILD_DATA_DIR
$oldPath = $env:PATH
try {
    if (!$SkipBuild) {
        & npm.cmd run build
        if ($LASTEXITCODE) { throw 'Frontend build failed' }
    }
    if (!(Test-Path -LiteralPath "$root\dist\index.html" -PathType Leaf)) { throw 'Missing dist/index.html' }
    if (!$SkipRuntimeSetup) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$root\tools\setup_runtime.ps1"
        if ($LASTEXITCODE) { throw 'Runtime setup failed' }
    }
    [IO.Directory]::CreateDirectory($stage) | Out-Null
    Copy-Tree "$root\dist" "$stage\dist"
    Copy-Tree "$root\scripts" "$stage\scripts" @("$root\scripts\tests")
    Copy-Tree "$root\references" "$stage\references" @("$root\references\history", "$root\references\templates")
    Copy-Tree "$root\runtime" "$stage\runtime" @("$root\runtime\git","$root\runtime\svn",'python.stage-*','python.old-*')
    Copy-Tree $GitSource "$stage\runtime\git"
    Copy-Tree $SvnSource "$stage\runtime\svn"
    Copy-Item -LiteralPath "$root\tools\start_web.bat" -Destination "$stage\Start-Web.bat"
    @"
Copy this folder to the server and run Start-Web.bat.
Configure project root, SVN URL and credentials in the browser settings.
Local settings are stored under .zbuild-data. Allow TCP 8000 for LAN access if needed.
Python, Node, Git and SVN are included. Project repositories must be reachable.
"@ | Set-Content -LiteralPath "$stage\DEPLOYMENT.txt" -Encoding UTF8

    $env:ZBUILD_RESOURCES_DIR = $stage
    $env:ZBUILD_DATA_DIR = "$stage\.zbuild-data"
    $env:PATH = "$stage\runtime\git\cmd;$stage\runtime\git\bin;$stage\runtime\svn\bin;$stage\runtime\node;$oldPath"
    & "$stage\runtime\git\cmd\git.exe" --version
    if ($LASTEXITCODE) { throw 'Bundled Git verification failed' }
    & "$stage\runtime\svn\bin\svn.exe" --version --quiet
    if ($LASTEXITCODE) { throw 'Bundled SVN verification failed' }
    & "$stage\runtime\node\node.exe" --version
    if ($LASTEXITCODE) { throw 'Bundled Node verification failed' }
    & "$stage\runtime\python\python.exe" -B -c "import os,sys; sys.path.insert(0,os.path.join(os.environ['ZBUILD_RESOURCES_DIR'],'scripts')); import aiohttp,openpyxl,paramiko,pymysql; import server.app"
    if ($LASTEXITCODE) { throw 'Bundled Python or server import failed' }
    [IO.Directory]::Move($stage, $OutputDir)
    Write-Host "Package: $OutputDir"
} finally {
    $env:ZBUILD_RESOURCES_DIR = $oldResources
    $env:ZBUILD_DATA_DIR = $oldData
    $env:PATH = $oldPath
    Pop-Location
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Force -Recurse }
}
