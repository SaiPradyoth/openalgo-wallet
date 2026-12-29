#Requires -Version 5.1
<#
.SYNOPSIS
    One-command Windows setup for OpenAlgo (this wallet-capped auto-trading fork).

.DESCRIPTION
    Checks every prerequisite (Python, the Windows Store's fake python.exe trap,
    Node.js, uv), installs what it safely can, syncs backend dependencies, builds
    the React frontend, creates .env on first run, and applies database
    migrations. Every step is idempotent - already-done work is detected and
    skipped, so re-running this after a partial failure (or just to check
    everything is still in order) is always safe.

    Written out step by step rather than compressed, on purpose: if a step
    fails, the error points at exactly one thing, not a wall of chained
    commands.

.PARAMETER Start
    After setup finishes, also start the app (uv run app.py).

.EXAMPLE
    .\setup.ps1
    .\setup.ps1 -Start
#>

param(
    [switch]$Start
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = $PSScriptRoot
Set-Location $ProjectRoot

function Write-Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Write-Ok($text) { Write-Host "    OK: $text" -ForegroundColor Green }
function Write-Warn($text) { Write-Host "    ! $text" -ForegroundColor Yellow }
function Write-Fail($text) { Write-Host "    FAILED: $text" -ForegroundColor Red }

Write-Host @"
========================================================
 OpenAlgo Wallet Setup - Windows
========================================================
"@ -ForegroundColor Blue

# ---------------------------------------------------------------------------
# 1. Python: detect, and specifically catch the Windows Store's fake
#    python.exe (an "App Execution Alias"), which answers to `python` on
#    PATH even when a real Python is installed, and prints a Store prompt
#    instead of running anything. This is the single most common reason
#    "python is installed but the terminal says it isn't" on Windows.
# ---------------------------------------------------------------------------

Write-Step "Checking Python"

function Test-WindowsStorePythonStub {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    return $cmd -and ($cmd.Source -like "*WindowsApps*")
}

$pythonOk = $false
if (Test-WindowsStorePythonStub) {
    Write-Warn "The 'python' command resolves to the Windows Store's placeholder, not a real install."
    Write-Warn "Fix: Start menu -> search 'Manage App Execution Aliases' -> turn OFF 'App Installer python.exe' and 'python3.exe'."
    Write-Warn "Then close this window, open a new one, and re-run setup.ps1."
} else {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        $verOutput = & python --version 2>&1
        Write-Ok "Found $verOutput at $($pythonCmd.Source)"
        $pythonOk = $true
    } else {
        Write-Warn "No 'python' command found on PATH."
        Write-Warn "Install Python from https://www.python.org/downloads/ (check 'Add to PATH'), or run: winget install Python.Python.3.12"
    }
}

# ---------------------------------------------------------------------------
# 2. Node.js (for the frontend build)
# ---------------------------------------------------------------------------

Write-Step "Checking Node.js"

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if ($nodeCmd) {
    Write-Ok "Found $(& node --version)"
} else {
    Write-Warn "No 'node' command found on PATH."
    Write-Warn "Install Node.js 22+ from https://nodejs.org/, or run: winget install OpenJS.NodeJS.LTS"
    Write-Warn "Open a new terminal after installing, then re-run setup.ps1."
}

if (-not $pythonOk -or -not $nodeCmd) {
    Write-Fail "Install the missing prerequisite(s) above, open a NEW terminal, and re-run this script."
    exit 1
}

# ---------------------------------------------------------------------------
# 3. uv: the package manager OpenAlgo's backend uses. Installed via pip if
#    missing - this is the one install this script does fully on its own,
#    since pip installing a pure-Python package needs no compiler and no
#    admin rights.
# ---------------------------------------------------------------------------

Write-Step "Checking uv"

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCmd) {
    Write-Ok "Found $(& uv --version)"
} else {
    Write-Warn "uv not found. Installing with pip..."
    python -m pip install uv
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "pip install uv failed. Install it manually: pip install uv"
        exit 1
    }
    # Refresh PATH for this session (pip installs its Scripts folder there).
    $env:PATH = "$env:PATH;$(python -c 'import sysconfig; print(sysconfig.get_path(\"scripts\"))')"
    Write-Ok "uv installed."
}

# ---------------------------------------------------------------------------
# 4. A Python version with precompiled wheels available. OpenAlgo needs
#    3.12+, and the newest Python release (the one python.org installs by
#    default) often has no precompiled wheels yet for matplotlib's
#    dependency chain, which fails with a C-compiler error unless Visual
#    C++ Build Tools are installed. Side-stepping that entirely: let uv
#    manage its own Python 3.12, which does have wheels, rather than
#    whatever version happens to be on PATH.
# ---------------------------------------------------------------------------

Write-Step "Ensuring a known-good Python (3.12) for OpenAlgo's dependencies"
uv python install 3.12
if ($LASTEXITCODE -ne 0) {
    Write-Fail "uv could not install Python 3.12. See the error above."
    exit 1
}
Write-Ok "Python 3.12 is available to uv."

# ---------------------------------------------------------------------------
# 5. Backend dependencies
# ---------------------------------------------------------------------------

Write-Step "Installing backend dependencies (uv sync --python 3.12)"
uv sync --python 3.12
if ($LASTEXITCODE -ne 0) {
    Write-Fail "uv sync failed. See the error above."
    exit 1
}
Write-Ok "Backend dependencies installed."

# ---------------------------------------------------------------------------
# 6. Frontend build
# ---------------------------------------------------------------------------

Write-Step "Building the frontend (this takes a few minutes the first time)"
Push-Location (Join-Path $ProjectRoot "frontend")
try {
    npm install
    if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "npm run build failed" }
} catch {
    Write-Fail $_
    Pop-Location
    exit 1
}
Pop-Location
Write-Ok "Frontend built."

# ---------------------------------------------------------------------------
# 7. .env - created from .sample.env on first run only. Never overwritten:
#    it holds your security keys and broker credentials once you add them.
# ---------------------------------------------------------------------------

Write-Step "Checking .env"
$envPath = Join-Path $ProjectRoot ".env"
if (Test-Path $envPath) {
    Write-Ok ".env already exists - left untouched."
} else {
    Copy-Item (Join-Path $ProjectRoot ".sample.env") $envPath
    Write-Ok ".env created from .sample.env. Fresh security keys are generated the first time you run the app."
}

# ---------------------------------------------------------------------------
# 8. Database migrations - idempotent, safe to run every time.
# ---------------------------------------------------------------------------

Write-Step "Applying database migrations"
uv run --python 3.12 upgrade/migrate_all.py
if ($LASTEXITCODE -ne 0) {
    Write-Fail "Migrations failed. See the error above."
    exit 1
}
Write-Ok "Database is up to date."

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------

Write-Host "`n========================================================" -ForegroundColor Blue
Write-Host " Setup complete." -ForegroundColor Green
Write-Host "========================================================" -ForegroundColor Blue
Write-Host "Start OpenAlgo with:  uv run app.py"
Write-Host "Then open:            http://127.0.0.1:5000"
Write-Host "Wallet dashboard:     http://127.0.0.1:5000/wallet"
Write-Host "Read docs/WALLET_AUTOTRADER.md before connecting a broker or setting a wallet amount."

if ($Start) {
    Write-Step "Starting OpenAlgo (uv run app.py) - leave this window open"
    uv run --python 3.12 app.py
}
