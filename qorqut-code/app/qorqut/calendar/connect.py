import json
import os
from pathlib import Path

from qorqut_system import private_files


def save_connection(path, identity, connection):
    path = Path(path)
    data = json.loads(path.read_text()) if path.exists() else {}
    data.setdefault("connections", {})[identity] = connection
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = private_files.make_temporary_file(folder=path.parent, prefix=".calendar-")
    try:
        with os.fdopen(handle, "w") as output:
            output.write(json.dumps(data, indent=2) + "\n")
            output.flush()
            os.fsync(handle)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
