"""
Put a "DBMigrate Pro" icon on the Windows Desktop (and Start menu) that opens
the desktop app with a double-click — no console window, no `python main.py`.

    python scripts/create_desktop_shortcut.py

The shortcut runs pythonw.exe on this checkout's main.py, so it always starts
the code you have checked out. Logs go to ~/.dbmigratepro/logs/ (see
core/app_logging.py). Re-run after moving the checkout or changing Python.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICON = ROOT / "assets" / "dbmigratepro.ico"
NAME = "DBMigrate Pro"


def pythonw() -> str:
    """The windowless interpreter matching the one running this script."""
    beside = Path(sys.executable).with_name("pythonw.exe")
    if beside.exists():
        return str(beside)
    found = shutil.which("pythonw")
    if not found:
        sys.exit("pythonw.exe not found — install Python from python.org or the Store")
    return found


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def create(lnk: Path, target: str) -> None:
    # WScript.Shell through PowerShell: no pywin32 dependency.
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut(" + _ps_quote(str(lnk)) + ");"
        f"$s.TargetPath = {_ps_quote(target)};"
        f"$s.Arguments = {_ps_quote(chr(34) + str(ROOT / 'main.py') + chr(34))};"
        f"$s.WorkingDirectory = {_ps_quote(str(ROOT))};"
        f"$s.IconLocation = {_ps_quote(str(ICON) + ',0')};"
        f"$s.Description = {_ps_quote('DBMigrate Pro — database migration')};"
        "$s.Save()"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True)


def main() -> None:
    if sys.platform != "win32":
        sys.exit("Windows only")
    if not ICON.exists():
        sys.exit(f"missing {ICON} — run scripts/make_icon.py")
    target = pythonw()
    desktop = Path(os.environ["USERPROFILE"]) / "Desktop"
    onedrive = Path(os.environ.get("OneDrive", "")) / "Desktop"
    if not desktop.exists() and onedrive.exists():
        desktop = onedrive
    start_menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    for folder in (desktop, start_menu):
        lnk = folder / f"{NAME}.lnk"
        create(lnk, target)
        print(f"created {lnk}")
    print(f"  runs: {target} \"{ROOT / 'main.py'}\"")


if __name__ == "__main__":
    main()
