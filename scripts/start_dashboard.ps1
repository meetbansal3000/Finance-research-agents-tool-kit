$ErrorActionPreference = "Stop"
$ProjectDir = "D:\AI-Workspace\finance agents for research"
$PyExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$LogOut = Join-Path $ProjectDir "journal\streamlit_stdout.log"
$LogErr = Join-Path $ProjectDir "journal\streamlit_stderr.log"

# Stop any stale Streamlit process listening on 8501
$existing = Get-NetTCPConnection -LocalPort 8501 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
foreach ($procId in $existing) {
    if ($procId -gt 0) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Milliseconds 500

# Launch persistent detached Streamlit server with file watcher disabled for fast startup & zero spurious reloads
Start-Process -FilePath $PyExe `
    -ArgumentList "-m", "streamlit", "run", "dashboard.py", "--server.port", "8501", "--server.address", "127.0.0.1", "--server.headless", "true", "--server.fileWatcherType", "none" `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LogOut `
    -RedirectStandardError $LogErr

# Wait up to 20s for port 8501 to listen
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    $conn = Get-NetTCPConnection -LocalPort 8501 -State Listen -ErrorAction SilentlyContinue
    if ($conn) {
        $ready = $true
        break
    }
}

if ($ready) {
    Write-Output "STREAMLIT_LIVE: http://127.0.0.1:8501"
} else {
    Write-Error "Streamlit failed to bind port 8501. Check $LogErr"
}
