import hashlib
import json
import os
from pathlib import Path

from qorqut_system import places, processes

from .errors import refuse


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _persistent(selection, plan, recipe, runtime, pid, argv):
    """Workspace, package sources and interpreter of the persistent installation, when it is what the plan selected."""
    from .installation import validate_config
    refuse(set(selection) != {"config", "config_sha256", "manifest_sha256"}, "Invalid persistent adoption selection")
    path = Path(selection["config"])
    refuse(not path.is_absolute(), "Persistent adoption config must be absolute")
    raw = path.read_bytes()
    refuse(_sha256(raw) != selection["config_sha256"], "Persistent adoption configuration changed")
    config = validate_config(json.loads(raw))
    workspace, sources = Path(config["root"]), Path(config["package_sources"])
    raw = (runtime / "manifest.json").read_bytes()
    refuse((workspace / "current").resolve(strict=True) != runtime or _sha256(raw) != selection["manifest_sha256"]
           or config["service"] != plan["installation"]["service"] or config["projects_root"] != recipe["projects_root"],
           "Persistent adoption runtime changed")
    manifest = json.loads(raw)
    interpreter = str(Path(manifest["python"]))
    environment = processes.environ_strict(pid)
    refuse(argv[0] != interpreter or manifest["components"]["core"]["path"] not in argv
           or environment.get("QORQUT_PACKAGE_SOURCES") != str(sources), "Persistent adoption service identity differs")
    os.environ["QORQUT_INSTALLATION_CONFIG"] = str(path)
    return workspace, sources, interpreter


def resolve(plan, recipe, runtime_path):
    """(workspace, interpreter) of the running service; also points this process at the same package sources."""
    runtime = Path(runtime_path).resolve(strict=True)
    pid = places.service_main_pid(plan["installation"]["service"])
    argv = processes.cmdline_parts(pid)
    selection = recipe.get("persistent_installation")
    if selection is None:
        intended = Path(plan["installation"]["release_root"], plan["release_id"])
        refuse(runtime != intended.resolve(), "runtime is not this release")
        workspace, sources, interpreter = runtime, runtime / "package-sources.json", str(runtime / "core/.venv/bin/python")
    else:
        workspace, sources, interpreter = _persistent(selection, plan, recipe, runtime, pid, argv)
    refuse("--workspace" not in argv or Path(argv[argv.index("--workspace") + 1]).resolve() != workspace,
           "selected runtime is not the running service")
    os.environ["QORQUT_PACKAGE_SOURCES"] = str(sources)
    return workspace, interpreter
