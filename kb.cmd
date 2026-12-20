@echo off
rem kb -- local knowledge base tool (no network). Resolves .kb\config.json upward from cwd.
rem Sync with remote hosts is a separate action: python tools\kb\kb_sync.py
setlocal
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0kb.ps1" %*