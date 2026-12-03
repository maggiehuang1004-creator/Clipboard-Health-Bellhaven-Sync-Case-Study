@echo off
rem Same daily schedule for a Windows machine (the one used for the demo).
rem Run this file once from the repository root to register the task:
rem     schedule\windows-task.cmd
rem Remove it again with:
rem     schtasks /Delete /TN "bellhaven-sync" /F

set "REPO=%~dp0.."
schtasks /Create /F /TN "bellhaven-sync" /SC DAILY /ST 06:15 ^
  /TR "cmd /c cd /d \"%REPO%\" && python -m bellhaven_sync run --trigger schedule >> data\sync.log 2>&1"
