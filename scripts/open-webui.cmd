@echo off
setlocal
for /f %%c in ('powershell -NoProfile -Command "[System.Text.Encoding]::UTF8.CodePage"') do chcp %%c >nul
set PYTHONUTF8=1
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m clytie webui open
) else (
  python -m clytie webui open
)
endlocal
