@echo off
setlocal DisableDelayedExpansion
if "%~1"=="" title AI Group Chat
set "framework_python=%~dp0.venv\Scripts\python.exe"
if not exist "%framework_python%" (
    python -m venv "%~dp0.venv" || goto :failed
)
"%framework_python%" -c "from claude_agent_sdk import ClaudeSDKClient; from python_multipart import MultipartParser; from importlib.metadata import version; assert tuple(map(int,version('python-multipart').split('.')[:3])) >= (0,0,34)" >nul 2>&1
if errorlevel 1 (
    "%framework_python%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt" || goto :failed
)
if "%~1"=="" goto :desktop
"%framework_python%" "%~dp0run.py" %*
exit /b %errorlevel%

:desktop
"%framework_python%" "%~dp0run.py"
if errorlevel 1 goto :failed
exit /b 0

:failed
if "%~1"=="" pause
exit /b 1
