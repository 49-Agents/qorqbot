import base64
from importlib import metadata

from .support import ImportFailure, absolute, digest, relative

CONNECTORS = frozenset({"telegram", "whatsapp", "fastmail"})


def installed_source(source_id):
    if source_id not in CONNECTORS:
        raise ImportFailure("invalid_source", "Unsupported installed instruction owner")
    name = "qorqut-" + source_id
    try:
        wheel = metadata.distribution(name)
        record = wheel.read_text("RECORD")
        if not record:
            raise ValueError("A wheel RECORD is required")
        root, files = absolute(str(wheel.locate_file(""))), {}
        for item in wheel.files or ():
            path = str(item)
            if item.suffix not in {".py", ".md", ".json"} or not path.startswith(f"qorqut_{source_id}/"):
                continue
            relative(path)
            if item.hash is None or item.hash.mode != "sha256":
                raise ValueError("Instruction source has no SHA-256 RECORD entry: " + path)
            # RECORD holds unpadded base64.
            files[path] = base64.urlsafe_b64decode(item.hash.value + "=" * (-len(item.hash.value) % 4)).hex()
            if len(files[path]) != 64:
                raise ValueError("Invalid RECORD digest")
        if not files:
            raise ValueError("Installed wheel has no instruction resources")
        return {"root": str(root), "distribution": name, "version": wheel.version,
                "distribution_record_sha256": digest(record.encode()), "distribution_files": files}
    except (metadata.PackageNotFoundError, OSError, ValueError) as exc:
        raise ImportFailure("invalid_installed_source", f"Cannot use installed {name}: {exc}") from exc
