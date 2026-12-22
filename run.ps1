# Start the terminal using the project's virtualenv (creates it on first run).
# .\run.ps1 uses .env; .\run.ps1 father uses .env.father, for another account.
param([string]$Account)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
}
if (-not $Account -and -not (Test-Path ".env")) { Copy-Item ".env.example" ".env"; Write-Host "Created .env from .env.example - add your API keys." }
if ($Account) {
    if (-not (Test-Path ".env.$Account")) {
        Copy-Item ".env.example" ".env.$Account"
        Write-Host "Created .env.$Account. Fill in its API keys, PORT and PAPER_PORT, then run this again."
        exit
    }
    .\.venv\Scripts\python.exe -m backend $Account
} else {
    .\.venv\Scripts\python.exe -m backend
}
