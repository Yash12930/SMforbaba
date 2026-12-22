# Starts Gamma Desk using the project's virtualenv (creates it on first run).
#   .\run.ps1               every account: .env, and each .env.NAME with an API key, each in its own window
#                           (one already running is left alone; with only .env, it runs in this window)
#   .\run.ps1 harsh         that account only, in this window. "main" is the one in .env
#   .\run.ps1 harsh sunil   new names: creates .env.harsh and .env.sunil with free ports, to fill in
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Names)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    python -m venv .venv
    & $py -m pip install --upgrade pip
    & $py -m pip install -r requirements.txt
}
if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env"; Write-Host "Created .env from .env.example - add your API keys." }

function Get-EnvPath([string]$Name) { Join-Path $PSScriptRoot $(if ($Name -eq "main") { ".env" } else { ".env.$Name" }) }
function Read-Setting([string]$Name, [string]$Key, [string]$Default) {
    $v = ""
    foreach ($line in [IO.File]::ReadAllLines((Get-EnvPath $Name))) {
        if ($line -match "^\s*$Key\s*=(.*)$") { $v = ($Matches[1] -replace "(^|\s)#.*$", "").Trim().Trim("'`"") }
    }
    if ($v) { $v } else { $Default }
}
function Get-Accounts {
    "main"
    Get-ChildItem -Force -File | Where-Object { $_.Name -match "^\.env\.([A-Za-z0-9_-]+)$" -and $_.Name -ne ".env.example" } |
        ForEach-Object { $_.Name.Substring(5) } | Sort-Object
}
function Test-Listening([int]$Port) {
    $c = New-Object Net.Sockets.TcpClient
    try { $c.Connect("127.0.0.1", $Port); $true } catch { $false } finally { $c.Close() }
}
function New-Account([string]$Name) {
    if ($Name -notmatch "^[A-Za-z0-9_-]+$" -or $Name -eq "example") { throw "Account name '$Name': use letters, digits, - and _ (not 'example')" }
    $used = @(Get-Accounts | ForEach-Object { [int](Read-Setting $_ "PORT" "8000"); [int](Read-Setting $_ "PAPER_PORT" "8001") })
    $port = 8010
    while ($used -contains $port -or $used -contains ($port + 1)) { $port += 10 }
    $text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot ".env.example"))
    $text = $text -replace "(?m)^PORT=[^\r\n]*", "PORT=$port" -replace "(?m)^PAPER_PORT=[^\r\n]*", "PAPER_PORT=$($port + 1)"
    $text = $text -replace "(?m)^DATA_DIR=[^\r\n]*", "DATA_DIR=data-$($Name.ToLower())" -replace "127\.0\.0\.1:8000/api", "127.0.0.1:$port/api"
    [IO.File]::WriteAllText((Get-EnvPath $Name), $text)
    Write-Host "Created .env.$Name - add its KITE_API_KEY and KITE_API_SECRET."
    Write-Host "  Redirect URL for its Kite app: http://127.0.0.1:$port/api/auth/kite/callback"
}

# the first account can be called by its ACCOUNT_NAME too
$first = Read-Setting "main" "ACCOUNT_NAME" "main"
$Names = @($Names | Where-Object { $_ } | ForEach-Object { if ($_ -eq $first) { "main" } else { $_ } })
$new = @($Names | Where-Object { -not (Test-Path (Get-EnvPath $_)) })
if ($new) {
    $new | ForEach-Object { New-Account $_ }
    Write-Host "Then run .\run.ps1 to start every account."
    exit
}
$start = @(if ($Names) { $Names } else { Get-Accounts })
if ($start.Count -eq 1) {
    if ($start[0] -eq "main") { & $py -m backend } else { & $py -m backend $start[0] }
    exit $LASTEXITCODE
}

$opened = @()
foreach ($a in $start) {
    $label = if ($a -eq "main") { $first } else { $a }
    $port = [int](Read-Setting $a "PORT" "8000")
    if ($a -ne "main" -and (Read-Setting $a "DATA_PROVIDER" "kite") -eq "kite" -and -not (Read-Setting $a "KITE_API_KEY" "")) {
        Write-Host "$label : skipped, no KITE_API_KEY in .env.$a"
    } elseif (Test-Listening $port) {
        Write-Host "$label : already running, http://127.0.0.1:$port"
    } else {
        $cmd = "`$Host.UI.RawUI.WindowTitle = 'Gamma Desk - $label'; & '$($PSCommandPath -replace "'", "''")' $a"
        $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
        Start-Process powershell.exe -WindowStyle Minimized -ArgumentList "-NoProfile -NoExit -ExecutionPolicy Bypass -EncodedCommand $enc"
        $opened += [pscustomobject]@{ Label = $label; Port = $port }
    }
}
foreach ($o in $opened) {
    $until = (Get-Date).AddSeconds(45)
    while (-not ($up = Test-Listening $o.Port) -and (Get-Date) -lt $until) { Start-Sleep -Milliseconds 300 }
    if ($up) { Write-Host "$($o.Label) : started, http://127.0.0.1:$($o.Port)" }
    else { Write-Host "$($o.Label) : NOT started. The reason is in its window, 'Gamma Desk - $($o.Label)'" -ForegroundColor Red }
}
Write-Host "Each account runs in its own minimized window. Closing a window stops that account."
