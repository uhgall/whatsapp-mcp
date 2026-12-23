"""Check an independent launchd process without touching the running server.

A shell may inherit Terminal's privacy permissions. A running server might have
received one-session consent. Neither verifies access after the next launch.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check_launch(timeout: float = 8.0) -> str:
    """Run a one-shot job with the service interpreter. Leave no permanent plist."""
    domain = f"gui/{os.getuid()}"
    with tempfile.TemporaryDirectory(prefix="whatsapp-access-") as tmp:
        directory = Path(tmp)
        label = "com.whatsapp-mcp.access." + directory.name
        out = directory / "result"
        plist = directory / f"{label}.plist"
        env = {"HOME": str(Path.home())}
        if os.environ.get("WHATSAPP_DB_DIR"):
            env["WHATSAPP_DB_DIR"] = os.environ["WHATSAPP_DB_DIR"]
        job = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-I", str(Path(__file__).resolve()), "--probe"],
            "EnvironmentVariables": env,
            "WorkingDirectory": str(ROOT),
            "RunAtLoad": True,
            "ExitTimeOut": 1,
            "StandardOutPath": str(out),
        }
        plist.write_bytes(plistlib.dumps(job))
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True, timeout=10)
        try:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if out.is_file() and (result := out.read_text().strip()):
                    return result
                time.sleep(0.1)
            return "timeout"
        finally:
            subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True, timeout=5)


def main() -> int:
    if sys.argv[1:] == ["--probe"]:
        from whatsapp_mcp.db import probe_chat_storage, resolve_db_dir

        print(probe_chat_storage(resolve_db_dir() / "ChatStorage.sqlite"))
        return 0
    try:
        result = check_launch()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not run the background access check. {exc}", file=sys.stderr)
        return 1
    if result == "ok":
        print("A fresh launchd process opened WhatsApp read-only.")
        return 0
    if result == "missing":
        print("ChatStorage.sqlite not found. Check WhatsApp Desktop and WHATSAPP_DB_DIR.")
    elif result in {"denied", "timeout"}:
        print(f"WhatsApp access check returned {result}. Check for a pending macOS permission dialog.")
        print("For unattended access, see ./install.sh --permissions")
    else:
        print("Could not read the WhatsApp schema. Check database availability and format.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
