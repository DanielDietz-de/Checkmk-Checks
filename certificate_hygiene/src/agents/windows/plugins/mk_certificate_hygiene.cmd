@echo off
setlocal DisableDelayedExpansion
rem Resolve the fixed 64-bit installation, including when a 32-bit agent calls us.
if defined ProgramW6432 (
    set "CERT_HYGIENE_PWSH=%ProgramW6432%\PowerShell\7\pwsh.exe"
) else (
    set "CERT_HYGIENE_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
)
if not exist "%CERT_HYGIENE_PWSH%" goto :missing
set "CERT_HYGIENE_SCRIPT=%ProgramData%\checkmk\agent\bin\mk_certificate_hygiene.ps1"
if not exist "%CERT_HYGIENE_SCRIPT%" set "CERT_HYGIENE_SCRIPT=%~dp0mk_certificate_hygiene.ps1"
if not exist "%CERT_HYGIENE_SCRIPT%" goto :script_missing
"%CERT_HYGIENE_PWSH%" -NoLogo -NoProfile -NonInteractive -File "%CERT_HYGIENE_SCRIPT%" -ConfigPath "%ProgramData%\checkmk\agent\config\certificate_hygiene.windows.json"
exit /b %ERRORLEVEL%

:missing
set "CERT_HYGIENE_ERROR=pwsh7_unavailable"
goto :failed

:script_missing
set "CERT_HYGIENE_ERROR=collector_script_unavailable"

:failed
echo ^<^<^<certificate_hygiene:sep(0)^>^>^>
echo {"schema_version":1,"collector_version":"1.1.0","platform":"windows","observed_at":0,"scan":{"complete":false,"roots":[],"excluded_paths":[],"scanned_files":0,"candidate_files":0,"error_count":1,"skipped_files":0,"duration_seconds":0,"errors":[{"code":"%CERT_HYGIENE_ERROR%","path":""}],"limit_reached":false,"content_scan_bytes":65536,"max_file_size":2097152,"total_read_bytes":0},"files":[]}
exit /b 0
