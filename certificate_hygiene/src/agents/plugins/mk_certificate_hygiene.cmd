@echo off
setlocal DisableDelayedExpansion
rem Resolve the fixed 64-bit installation, including when a 32-bit agent calls us.
if defined ProgramW6432 (
    set "CERT_HYGIENE_PWSH=%ProgramW6432%\PowerShell\7\pwsh.exe"
) else (
    set "CERT_HYGIENE_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
)
if not exist "%CERT_HYGIENE_PWSH%" goto :missing
"%CERT_HYGIENE_PWSH%" -NoLogo -NoProfile -NonInteractive -File "%~dp0mk_certificate_hygiene.ps1"
exit /b %ERRORLEVEL%

:missing
echo ^<^<^<certificate_hygiene:sep(0)^>^>^>
echo {"schema_version":1,"collector_version":"1.0.0","platform":"windows","observed_at":0,"scan":{"complete":false,"roots":[],"excluded_paths":[],"scanned_files":0,"candidate_files":0,"error_count":1,"skipped_files":0,"duration_seconds":0,"errors":[{"code":"pwsh7_unavailable","path":""}],"limit_reached":false,"content_scan_bytes":65536,"max_file_size":2097152,"total_read_bytes":0},"files":[]}
exit /b 0
