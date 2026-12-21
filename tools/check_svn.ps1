$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = "$root\runtime\python\python.exe"
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command py.exe,python.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1).Source
    if (!$python) { throw 'Python not found. Run tools\setup_runtime.ps1 or install Python.' }
}

$previous = $env:ZBUILD_CHECK_ROOT
try {
    $env:ZBUILD_CHECK_ROOT = $root
    $code = @"
import os, sys, subprocess
root = os.environ['ZBUILD_CHECK_ROOT']
os.environ.setdefault('ZBUILD_DATA_DIR', os.path.join(root, '.zbuild-data'))
os.environ.setdefault('ZBUILD_RESOURCES_DIR', root)
sys.path.insert(0, os.path.join(root, 'scripts'))
from tools.bundled import bundled_svn
from tools.detect import find_tool
svn = bundled_svn() or find_tool('svn')
if not svn:
    sys.exit('Install SlikSvn or provide runtime/svn/bin/svn.exe and its DLLs.')
version = subprocess.check_output([svn, '--version', '--quiet'], timeout=10, text=True).strip()
if not version:
    sys.exit('Empty SVN version from ' + svn)
print('SVN detection OK:', svn, '(version ' + version + ')')
"@
    & $python -B -c $code
    if ($LASTEXITCODE) { throw "SVN check failed (exit $LASTEXITCODE)." }
} finally {
    $env:ZBUILD_CHECK_ROOT = $previous
}
