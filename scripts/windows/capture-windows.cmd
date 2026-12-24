@echo off
setlocal EnableExtensions
set "SCRIPT=%~dp0capture_windows.py"
if not exist "%SCRIPT%" (
  call :say "W+mUmeivr10g5om+5LiN5YiwIGNhcHR1cmVfd2luZG93cy5wee+8jOivt+aKiuacrCBjbWQg5ZKMIGNhcHR1cmVfd2luZG93cy5weSDmlL7lnKjlkIzkuIDnm67lvZXlho3ov5DooYzjgII="
  pause
  exit /b 1
)

set "PY="
set "PYARGS="
call :try py "-3"
if not defined PY call :try python ""
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY call :try "%%~D\python.exe" ""
if not defined PY for /d %%D in ("%ProgramFiles%\Python3*") do if not defined PY call :try "%%~D\python.exe" ""
if not defined PY (
  call :say "W+mUmeivr10g6L+Z5Y+w55S16ISR5LiK5rKh5pyJ5qOA5rWL5YiwIFB5dGhvbiAz44CC"
  call :say "6K+35YiwIGh0dHBzOi8vd3d3LnB5dGhvbi5vcmcvZG93bmxvYWRzLyDlronoo4UgUHl0aG9uIDMuMTAg5oiW5pu06auY54mI5pys77yM"
  call :say "5a6J6KOF5pe25Yu+6YCJIEFkZCBweXRob24uZXhlIHRvIFBBVEjvvIzoo4Xlrozph43mlrDlj4zlh7vmnKzohJrmnKzjgII="
  pause
  exit /b 1
)

chcp 65001 >nul
"%PY%" %PYARGS% "%SCRIPT%" %*
set "CODE=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %CODE%

:try
"%~1" %~2 -c "import sys" >nul 2>nul
if errorlevel 1 exit /b 1
set "PY=%~1"
set "PYARGS=%~2"
exit /b 0

:say
powershell -NoProfile -ExecutionPolicy Bypass -Command "Write-Host ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%~1')))" 2>nul || echo capture-windows: see docs/CAPTURE.md for setup
exit /b 0
