#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parent
FILES = ("guac-manifest.json", "click-clipboard.css", "click-clipboard.js", "click-focus.js")
EPOCH_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def build(output: Path) -> str:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as jar:
            for name in FILES:
                source = ROOT / name
                if not source.is_file():
                    raise FileNotFoundError(source)
                entry = zipfile.ZipInfo(name, EPOCH_ZIP_DATE)
                entry.compress_type, entry.create_system = zipfile.ZIP_DEFLATED, 3  # 3: Unix
                entry.external_attr = 0o100644 << 16
                jar.writestr(entry, source.read_bytes())
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print(f"{output} sha256={digest}")
    return digest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "dist/guacamole-click-focus-1.0.0.jar")
    build(parser.parse_args().output)


if __name__ == "__main__":
    main()
