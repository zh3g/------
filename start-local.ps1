param(
    [int] $Port = $(if ($env:CHARTAUDIT_PORT) { $env:CHARTAUDIT_PORT } else { 8872 }),
    [switch] $RebuildFrontend,
    [switch] $BackendOnly
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $chartLocalPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $chartLocalPython -PathType Leaf)) {
        throw 'Create the project environment first: py -3.12 -m venv .venv'
    }
    if (-not $BackendOnly -and ($RebuildFrontend -or -not (Test-Path -LiteralPath 'frontend/dist/index.html' -PathType Leaf))) {
        if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
            throw 'Install Node.js 22+ with npm on PATH, or use -BackendOnly.'
        }
        Push-Location -LiteralPath 'frontend'
        try {
            if ($RebuildFrontend -or -not (Test-Path -LiteralPath 'node_modules' -PathType Container)) {
                npm.cmd ci
                if ($LASTEXITCODE) { throw 'Installing frontend dependencies failed.' }
            }
            npm.cmd run build
            if ($LASTEXITCODE) { throw 'Building the frontend failed.' }
        } finally {
            Pop-Location
        }
    }
    & $chartLocalPython run_local.py --port $Port
    if ($LASTEXITCODE) { throw 'ChartAudit server exited with an error.' }
} finally {
    Pop-Location
}
