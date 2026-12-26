import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import uuid

from qorqut_system import host

from .errors import ReleaseError, refuse
from .io import atomic_json

# What the selection, the attestation and the receipt have in common.
_IDENTITY = ("destination_id", "mountpoint", "dataset_root", "dataset_id", "server", "export", "nfs_version")
_SELECTION = {*_IDENTITY, "verification_path", "verification_sha256", "receipt"}
_NFS4 = re.compile(r"4(?:\.[012])?")


def _read_record(path):
    refuse(not isinstance(path, str) or not os.path.isabs(path) or os.path.islink(path) or not os.path.isfile(path),
           f"missing absolute regular binding record: {path}")
    refuse(Path(path).resolve() != Path(path), f"binding record has an aliased ancestor: {path}")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def mount_observations():
    return host.mounts()


def _addresses(name):
    return {entry[4][0] for entry in socket.getaddrinfo(name, None)}


def local_server(server):
    name = server.strip("[]").lower().rstrip(".")
    own_names = {"localhost", socket.gethostname(), socket.getfqdn()}
    if name in {own.lower() for own in own_names} or name.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
        if address.is_loopback or address.is_unspecified:
            return True
    except ValueError:
        pass
    try:
        remote = _addresses(name)
        try:
            local = host.local_addresses()
        except (OSError, ValueError, IndexError):
            raise ReleaseError("local network identity is unavailable; cannot verify independent backup") from None
        return (not remote.isdisjoint(local.union(*map(_addresses, own_names)))
                or any(ipaddress.ip_address(address).is_loopback for address in remote))
    except socket.gaierror:
        raise ReleaseError("backup server identity cannot be resolved") from None


def _inside(path, parent):
    return path.startswith(parent.rstrip("/") + "/")


def _approved_mount(config):
    mountpoint, root = config["mountpoint"], config["dataset_root"]
    mounts = mount_observations()
    found = [mount for mount in mounts if mount["mountpoint"] == mountpoint]
    refuse(len(found) != 1, "approved backup mount is unavailable or ambiguous")
    mount = found[0]
    versions = [option.split("=", 1)[1] for option in mount["options"] if option.startswith(("vers=", "nfsvers="))]
    version = versions[-1] if versions else "4" if mount["filesystem"] == "nfs4" else None
    refuse(mount["filesystem"] not in ("nfs", "nfs4") or mount["source"] != f"{config['server']}:{config['export']}"
           or mount["root"] != "/" or "bind" in mount["options"] or version != config["nfs_version"],
           "backup mount/server/export/NFSv4 identity mismatch")
    # Another mount over the dataset, or below it, would replace what was attested.
    nested = (other["mountpoint"] for other in mounts if other["mountpoint"].startswith(mountpoint + "/"))
    refuse(any(other == root or root.startswith(other + "/") or other.startswith(root + "/") for other in nested),
           "backup dataset has an unexpected nested mount")
    return mount


def verify_backup_binding(config, *, _provision_receipt=False):
    """_provision_receipt leaves out the check of the receipt, which bind_backup writes next."""
    refuse(not isinstance(config, dict) or not _SELECTION | {"plan_digest"} <= set(config),
           "backup binding/verification is missing")
    refuse(any(not isinstance(config[key], str) for key in ("server", "export", "nfs_version")) or not config["server"]
           or not config["export"].startswith("/") or not _NFS4.fullmatch(config["nfs_version"]),
           "backup must identify the selected server/export and NFSv4 version")
    for name in ("mountpoint", "dataset_root"):
        path = config[name]
        refuse(not isinstance(path, str) or not os.path.isabs(path) or os.path.realpath(path) != path or not os.path.isdir(path),
               f"backup {name} is missing or aliased; no local fallback")
    root = config["dataset_root"]
    refuse(config["mountpoint"] == "/" or not _inside(root, config["mountpoint"]),
           "backup dataset must be inside its selected remote mount")
    refuse(local_server(config["server"]), "local/loopback backup server cannot protect host loss")
    mount = _approved_mount(config)
    refuse(_read_record(os.path.join(root, "dataset.json"))
           != {"schema_version": 1, "destination_id": config["destination_id"], "dataset_id": config["dataset_id"]},
           "backup dataset identity mismatch")

    def differs(record, keys):
        return record.get("schema_version") != 1 or any(record.get(key) != config[key] for key in keys)

    attestation = _read_record(config["verification_path"])
    refuse(_sha256(config["verification_path"]) != config["verification_sha256"], "backup verification bytes changed")
    refuse(differs(attestation, _IDENTITY) or not attestation.get("verified_by") or not attestation.get("verified_at")
           or attestation.get("different_host") is not True or attestation.get("survives_gallery_host_loss") is not True,
           "backup infrastructure attestation is incomplete or mismatched")
    restore = attestation.get("restore_evidence", {})
    evidence = _read_record(restore.get("path"))
    refuse(_sha256(restore["path"]) != restore.get("sha256") or evidence.get("outcome") != "verified"
           or evidence.get("destination_id") != config["destination_id"] or evidence.get("host_loss_exercised") is not True,
           "backup restore/host-loss evidence missing or changed")
    if not _provision_receipt:
        receipt = _read_record(config["receipt"])
        refuse(differs(receipt, (*_IDENTITY, "plan_digest", "verification_sha256"))
               or receipt.get("operation") != "bind-backup" or receipt.get("outcome") != "verified",
               "backup binding receipt belongs to another installation")
    return {"mount": mount, "binding_verification": config["verification_sha256"],
            "destination_id": config["destination_id"], "dataset_id": config["dataset_id"]}


def bind_backup(plan):
    config = {**plan["installation"]["session_backup"], "plan_digest": plan["plan_digest"]}
    verify_backup_binding(config, _provision_receipt=True)
    receipt = {"schema_version": 1, "operation": "bind-backup", "outcome": "verified",
               **{key: config[key] for key in (*_IDENTITY, "plan_digest", "verification_sha256")}}
    atomic_json(Path(config["receipt"]), receipt)
    verify_backup_binding(config)
    return receipt


def validate_backup_selection(config):
    refuse(not isinstance(config, dict) or set(config) != _SELECTION,
           "session_backup requires the fixed NFSv4 installation selection")
    for field in ("destination_id", "dataset_id"):
        try:
            uuid.UUID(config[field])
        except (ValueError, TypeError):
            raise ReleaseError(f"{field} must be a stable UUID") from None
    for field in ("mountpoint", "dataset_root", "verification_path", "receipt"):
        value = config[field]
        refuse(not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts,
               f"session_backup.{field} must be an absolute safe path")
    refuse(not _inside(config["dataset_root"], config["mountpoint"]), "backup dataset must belong to the configured mount")
    refuse(not isinstance(config["server"], str) or not config["server"] or not config["export"].startswith("/"),
           "session_backup must name the NFS server and export")
    refuse(not _NFS4.fullmatch(config["nfs_version"]), "session backup only supports NFSv4")
    refuse(not re.fullmatch(r"[0-9a-f]{64}", config["verification_sha256"]),
           "session_backup verification must bind exact evidence bytes")
