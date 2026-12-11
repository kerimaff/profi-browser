import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LABEL = "local.profi-browser"
DOMAIN = f"gui/{os.getuid()}"
AGENT = f"{DOMAIN}/{LABEL}"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launch(*args, check=True):
    subprocess.run(["/bin/launchctl", *args], check=check)


def install():
    config = ROOT / "config.json"
    if not config.exists() or not json.loads(config.read_text())["approved_live"]:
        sys.exit("Сначала настройте и проверьте аккаунт, затем разрешите запуск в config.json.")
    if PLIST.exists():
        launch("bootout", AGENT, check=False)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(ROOT / "browser.py"), "run", "--headless"],
        "RunAtLoad": True,
        "StandardOutPath": str(ROOT / "browser.log"),
        "StandardErrorPath": str(ROOT / "browser.log"),
    }))
    launch("enable", AGENT)
    launch("bootstrap", DOMAIN, str(PLIST))


if __name__ == "__main__":
    if sys.platform != "darwin":
        sys.exit("Доступно только в macOS.")
    if sys.argv[1:] == ["install"]:
        install()
    elif sys.argv[1:] == ["status"]:
        launch("print", AGENT)
    elif sys.argv[1:] == ["remove"]:
        launch("bootout", AGENT, check=False)
        PLIST.unlink(missing_ok=True)
    else:
        sys.exit("Использование: python mac-start.py install|status|remove")
