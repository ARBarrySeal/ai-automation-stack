@echo off
REM Start the AI stack on demand: Docker Desktop, the containers, and the
REM on-demand gateway (relay :7777 + mcpo tool bridge :8000, each started on
REM first use and stopped after 15 idle minutes). Nothing runs at Windows startup.
setlocal
cd /d "%~dp0"

docker info >nul 2>&1
if errorlevel 1 (
    echo Starting Docker Desktop...
    start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    :wait_docker
    timeout /t 3 /nobreak >nul
    docker info >nul 2>&1
    if errorlevel 1 goto wait_docker
)

echo Starting containers...
docker compose up -d
docker start postgres redis >nul 2>&1

powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if errorlevel 1 (
    echo Starting on-demand gateway...
    powershell -NoProfile -Command "Start-Process -WindowStyle Hidden -FilePath '.venv\Scripts\pythonw.exe' -ArgumentList 'scripts\ondemand_gateway.py'"
)

echo.
echo Ready: Open WebUI http://localhost:3000   n8n http://localhost:5678
echo Relay and tool bridge start by themselves when first used.
endlocal
