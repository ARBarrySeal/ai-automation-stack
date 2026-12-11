@echo off
REM Stop the AI stack: the on-demand gateway (and whatever it started) and the containers.
setlocal
cd /d "%~dp0"
echo Stopping on-demand gateway...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*ondemand_gateway*' } | ForEach-Object { taskkill /PID $_.ProcessId /T /F | Out-Null }"
echo Stopping containers...
docker compose stop
REM The standalone postgres/redis containers are shared with other projects; left running.
echo Stopped. Docker Desktop itself is still open; quit it from the tray if you like.
endlocal
