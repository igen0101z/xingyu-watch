@echo off
rem Starts XingYu and opens the console in the browser. Closing this window stops XingYu.
title XingYu
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0gateway\run.ps1" -Open %*
if errorlevel 1 pause
