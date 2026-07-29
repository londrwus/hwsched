@echo off
REM Double-click this file (or run it from cmd/PowerShell) to start the hwsched dashboard.
REM It just launches run.ps1 with an execution-policy bypass so Windows doesn't block it.
REM   run.cmd            start backend + frontend
REM   run.cmd -Sample    force the built-in sample data
REM   run.cmd -Test      run tests + typecheck, then exit
REM   run.cmd -Stop      stop anything on the two ports
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
echo.
pause
