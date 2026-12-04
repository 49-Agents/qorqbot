"""Enable Edge for the coordinator created by this installation's setup."""
import json
import os
from pathlib import Path
import pwd
import sqlite3
import sys
import tempfile
import uuid


def configure(root):
    instance = root / "instance"
    database = instance / "operations/.runtime/operations.sqlite3"
    if not database.is_file() or not (instance / "config/initialization-receipt.json").is_file():
        raise ValueError(f"Run ./qorqbot setup in {root} in Ubuntu first.")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    if not row or not row[0]:
        raise ValueError("Start Qorqbot in Ubuntu and finish creating Ordubashy, then run Start-Edge.cmd again.")
    agent = str(uuid.UUID(row[0])) + "\n"
    changed = False
    for name in ("windows-edge-browser-agent", "windows-edge-default-agent"):
        marker = instance / "config" / name
        if marker.is_file() and marker.read_text() == agent:
            continue
        with tempfile.NamedTemporaryFile(mode="w", dir=marker.parent, delete=False) as temp:
            temp.write(agent)
        os.replace(temp.name, marker)
        changed = True
    return {"user": pwd.getpwuid(os.getuid()).pw_name, "changed": changed}


if __name__ == "__main__":
    root = Path(sys.argv[1]).expanduser().resolve() if sys.argv[1:] and sys.argv[1] else Path.home() / "qorqbot"
    try:
        print(json.dumps(configure(root)))
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
