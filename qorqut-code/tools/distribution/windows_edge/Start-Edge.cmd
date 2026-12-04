@echo off
setlocal
where.exe node.exe >nul 2>&1
if errorlevel 1 (
  echo Install Node.js 22 or later for Windows, then run Start-Edge.cmd again.
  pause
  exit /b 1
)
node.exe "%~dp0edge\start.cjs" %*
if errorlevel 1 (
  pause
  exit /b 1
)
