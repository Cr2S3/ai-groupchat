"""Locate the current user's registered Codex packages without scanning WindowsApps."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def install_locations(package: str) -> list[Path]:
    if os.name != "nt" or not os.environ.get("SystemRoot"):
        return []
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
         "Get-AppxPackage -Name $env:GROUPCHAT_PACKAGE | "
         "Sort-Object { [version]$_.Version } -Descending | Select-Object -ExpandProperty InstallLocation"],
        env={**os.environ, "GROUPCHAT_PACKAGE": package}, creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    if result.returncode:
        return []
    return [Path(line.strip()) for line in result.stdout.splitlines() if Path(line.strip()).is_absolute()]
