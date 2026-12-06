# Starts the local app for manual testing with the REAL Alpha SMS API: Django backend, notification worker and web app.
# Uses only local_sms_test.sqlite3. Run again at any time to restart. -Stop stops all three.
param([switch]$Stop)
$ErrorActionPreference = 'Stop'
$server = Split-Path $PSScriptRoot -Parent
$client = Join-Path (Split-Path $server -Parent) 'Rent-A-Car-client'
$db = Join-Path $server 'local_sms_test.sqlite3'
$run = Join-Path $server '.local-run'
$python = Join-Path $server 'venv\Scripts\python.exe'

# stop whatever this script (or an earlier run) started
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'process_notifications|manage\.py"? runserver 127\.0\.0\.1:8000' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
foreach ($port in 8000, 3000) {
    foreach ($c in @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
    }
}
if ($Stop) { 'Stopped.'; return }
if (-not (Test-Path $db)) { throw "Missing $db. Run scripts\setup_local_sms_test.py first." }
if (-not (Test-Path (Join-Path $client '.next\BUILD_ID'))) { throw "Build the web app first: npx next build --webpack" }
New-Item -ItemType Directory -Force $run | Out-Null

# these win over .env, so the production database in .env is never used
$env:USE_SQLITE = '1'
$env:SQLITE_PATH = $db
$env:DJANGO_DEBUG = '1'
$env:NOTICE_DELIVERY = 'thread'
$env:PYTHONUNBUFFERED = '1'
Remove-Item Env:ALPHA_SMS_API_KEY, Env:SMS_LIVE_ALLOWED -ErrorAction SilentlyContinue   # use the saved key; Live stays locked

function Start-Part($name, $file, $arguments, $dir) {
    Start-Process -FilePath $file -ArgumentList $arguments -WorkingDirectory $dir -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $run "$name.out.log") -RedirectStandardError (Join-Path $run "$name.err.log") | Out-Null
}
Start-Part 'backend' $python 'manage.py runserver 127.0.0.1:8000 --noreload' $server
Start-Part 'worker' $python 'manage.py process_notifications --loop --interval 5' $server
Start-Part 'frontend' 'node.exe' 'node_modules\next\dist\bin\next start -p 3000 -H 127.0.0.1' $client   # this computer only: SMS here are real
"Started. Open http://localhost:3000   Logs: $run"
"SMS sent from this app are REAL and go only to approved test numbers."
