from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import threading
from typing import Any, Callable

from qorqut_system import private_files

from . import artifact_placement, local_integration
from .errors import ReleaseError, UncertainRemoteEffect, UnsupportedAdapter, explained, refuse, refuse_component
from .io import LeaseCheckedExecutor, atomic_write, digest, file_digest, text_digest
from .manifest import SHELL_SYNTAX, check_engine_recipe, is_repository_path


def _entry(path, relative):
    status = path.lstat()
    mode = stat.S_IMODE(status.st_mode)
    if stat.S_ISLNK(status.st_mode):
        return [relative, "symlink", private_files.read_link(path)]
    if stat.S_ISREG(status.st_mode):
        return [relative, "file", mode, file_digest(path)]
    refuse(not stat.S_ISDIR(status.st_mode), f"unsupported artifact entry type: {path}")
    return [relative, "directory", mode]


def tree_digest(root):
    names = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
    return digest([_entry(root / name, name) for name in names])


_tree_digest = tree_digest  # the name that plugin-adoption code of other calls imports


class SubprocessExecutor:
    def run(self, argv: list[str], *, check: bool=True) -> str:
        result = subprocess.run(argv, text=True, capture_output=True, check=False)
        if check and result.returncode:  # argv may hold paths, which only a failure would have to join
            raise ReleaseError(f"command failed ({result.returncode}): {' '.join(argv[:3])}")
        return result.stdout.strip()

    def write_file(self, path: Path, data: bytes, *, mode: int = 0o600) -> None:
        atomic_write(path, data, mode=mode)

    def copy_tree(self, source: Path, destination: Path) -> None:
        destination = str(Path(destination))
        self.run(["mkdir", "-p", destination])
        self.run(["cp", "-a", f"{source}/.", destination])

    def tree_digest(self, root: Path) -> str:
        return tree_digest(root)

    def file_digest(self, path: Path) -> str:
        return file_digest(path)

    def read_file(self, path: Path) -> bytes:
        return Path(path).read_bytes()

    def entry_digest(self, path: Path, relative: str="") -> str:
        return digest([_entry(Path(path), relative)])

    def entry_exists(self, path: Path) -> bool:
        return Path(path).exists() or Path(path).is_symlink()


# Remote hosts run these exact bytes. The base64 payload keeps the arguments out of the remote login shell.
_BOOTSTRAP = "import base64,json,os,sys; argv=json.loads(base64.urlsafe_b64decode(sys.argv[1])); os.execvp(argv[0],argv)"
_OWNED_BOOTSTRAP = """\
import base64,fcntl,json,os,socket,sys,time,uuid
payload=json.loads(base64.urlsafe_b64decode(sys.argv[1]))
argv=payload['argv']; directory=payload['directory']; token=payload['token']; command=payload['command']
owner_path=os.path.join(directory,'owner.json'); lock_path=os.path.join(directory,'owner.lock')
def process_start(pid):
    try: return open(f'/proc/{pid}/stat').read().rsplit(')',1)[1].split()[19]
    except (OSError,IndexError): return None
try:
    with open(lock_path,'a+') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        with open(owner_path,encoding='utf-8') as stream: owner=json.load(stream)
        now=time.time()
        if owner.get('owner') != token or float(owner.get('heartbeat_at',0))+float(owner.get('lease_seconds',0)) <= now: raise RuntimeError('owner-lost')
        active=owner.get('active_command')
        if not isinstance(active,dict) or active.get('id') != command or active.get('state') != 'pending_launch': raise RuntimeError('launch-cancelled')
        owner['heartbeat_at']=now
        owner['active_command']={'id':command,'state':'running','pid':os.getpid(),'host':socket.gethostname(),'process_start':process_start(os.getpid()),'started_at':active.get('started_at',now),'expires_at':now+600.0}
        temporary=owner_path+'.tmp-'+uuid.uuid4().hex
        with open(temporary,'w',encoding='utf-8') as stream:
            json.dump(owner,stream,sort_keys=True,separators=(',',':')); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary,owner_path)
except (OSError,ValueError,RuntimeError) as exc:
    print(str(exc) or 'owner-lost')
    raise SystemExit(75)
os.execvp(argv[0],argv)
"""
_WRITE_FILE = (
    "import base64,json,pathlib,sys; p,encoded,mode=json.loads(base64.urlsafe_b64decode(sys.argv[1])); "
    "p=pathlib.Path(p); p.parent.mkdir(parents=True, exist_ok=True); "
    "p.write_bytes(base64.b64decode(encoded)); p.chmod(int(mode, 8))")
_READ_FILE = "import base64,pathlib,sys; print(base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode())"
_ENTRY_EXISTS = (
    "import pathlib,sys; p=pathlib.Path(sys.argv[1]); print('present' if p.exists() or p.is_symlink() else 'missing')")
_TREE_DIGEST = r"""import hashlib,json,pathlib,stat,sys,os; root=pathlib.Path(sys.argv[1]); values=[]; 
for p in sorted(root.rglob('*'), key=lambda x: str(x.relative_to(root))):
 s=p.lstat(); rel=str(p.relative_to(root)); mode=stat.S_IMODE(s.st_mode)
 if stat.S_ISLNK(s.st_mode): values.append([rel,'symlink',os.readlink(p)])
 elif stat.S_ISREG(s.st_mode): values.append([rel,'file',mode,'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()])
 elif stat.S_ISDIR(s.st_mode): values.append([rel,'directory',mode])
 else: raise SystemExit('unsupported artifact entry: '+rel)
raw=(json.dumps(values,sort_keys=True,separators=(',',':'),ensure_ascii=True)+'\n').encode(); print('sha256:'+hashlib.sha256(raw).hexdigest())"""
_ENTRY_DIGEST = (
    "import hashlib,json,os,pathlib,stat,sys; "
    "p=pathlib.Path(sys.argv[1]); rel=sys.argv[2]; s=p.lstat(); mode=stat.S_IMODE(s.st_mode); "
    "entry=([rel,'symlink',os.readlink(p)] if stat.S_ISLNK(s.st_mode) else "
    "[rel,'file',mode,'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()] if stat.S_ISREG(s.st_mode) else "
    "[rel,'directory',mode] if stat.S_ISDIR(s.st_mode) else None)\n"
    "if entry is None:\n raise SystemExit('unsupported artifact entry')\n"
    "raw=(json.dumps([entry],sort_keys=True,separators=(',',':'),ensure_ascii=True)+'\\n').encode(); "
    "print('sha256:'+hashlib.sha256(raw).hexdigest())")


def _payload(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode("ascii")


class SSHExecutor(SubprocessExecutor):
    def __init__(self, host: str):
        self.host = host
        self._local = threading.local()

    @contextmanager
    def owner_context(self, directory: str, token: str, command: str):
        """Commands of this thread first claim the launch that the lock's owner record announces."""
        previous = getattr(self._local, "owner", None)
        self._local.owner = {"directory": directory, "token": token, "command": command}
        try:
            yield
        finally:
            self._local.owner = previous

    def _remote_command(self, argv):
        argv, owner = [str(item) for item in argv], getattr(self._local, "owner", None)
        bootstrap, value = (_OWNED_BOOTSTRAP, {"argv": argv, **owner}) if owner else (_BOOTSTRAP, argv)
        return f"python3 -I -c {shlex.quote(bootstrap)} {_payload(value)}"

    def run(self, argv: list[str], *, check: bool=True) -> str:
        result = subprocess.run(["ssh", "--", self.host, self._remote_command(argv)],
                                text=True, capture_output=True, check=False)
        if check:
            # ssh itself failed: the command may have started before the connection was lost.
            refuse(result.returncode == 255, f"remote command transport failed on {self.host}", UncertainRemoteEffect)
            refuse(result.returncode, f"remote command failed ({result.returncode}) on {self.host}")
        return result.stdout.strip()

    def _python(self, program, *arguments):
        return self.run(["python3", "-I", "-c", program, *map(str, arguments)])

    def write_file(self, path: Path, data: bytes, *, mode: int = 0o600) -> None:
        self._python(_WRITE_FILE, _payload([str(path), base64.b64encode(data).decode("ascii"), oct(mode)[2:]]))

    def copy_tree(self, source: Path, destination: Path, *,
                  launch_context: Callable[[str], Any] | None = None) -> None:
        launch = launch_context or (lambda command: nullcontext())
        with launch("copy-mkdir"):
            self.run(["mkdir", "-p", str(destination)])
        uncertain = f"artifact transfer to {self.host}:{destination} has an uncertain result"
        tar = subprocess.Popen(["tar", "-C", str(source), "-cf", "-", "."], stdout=subprocess.PIPE)
        try:
            with launch("copy-extract"):
                remote = f"tar -C {shlex.quote(str(destination))} -xf -"
                if getattr(self._local, "owner", None):
                    remote = self._remote_command(["tar", "-C", destination, "-xf", "-"])
                try:
                    result = subprocess.run(["ssh", "--", self.host, remote], stdin=tar.stdout,
                                            capture_output=True, check=False)
                except OSError as exc:
                    raise UncertainRemoteEffect(uncertain) from exc
                tar.stdout.close()
                refuse(tar.wait() or result.returncode, uncertain, UncertainRemoteEffect)
        finally:
            tar.stdout.close()
            tar.wait()

    def tree_digest(self, root: Path) -> str:
        return self._python(_TREE_DIGEST, root)

    def file_digest(self, path: Path) -> str:
        return "sha256:" + self.run(["sha256sum", str(path)]).split()[0]

    def entry_digest(self, path: Path, relative: str="") -> str:
        return self._python(_ENTRY_DIGEST, path, relative)

    def read_file(self, path: Path) -> bytes:
        encoded = self._python(_READ_FILE, path)
        try:
            return base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise ReleaseError(f"remote file read returned invalid data: {path}") from exc

    def entry_exists(self, path: Path) -> bool:
        return self._python(_ENTRY_EXISTS, path) == "present"


Executor = SubprocessExecutor | LeaseCheckedExecutor


@dataclass
class AdapterContext:
    plan: dict[str, Any]
    artifact_root: Path
    installation_config: dict[str, Any]
    executor: Executor
    components: tuple[dict[str, Any], ...] = ()
    stage_evidence: dict[str, dict[str, Any]] | None = None
    build_evidence: dict[str, dict[str, Any]] | None = None
    operation_intent: dict[str, Any] | None = None
    phase_callback: Callable[[str, dict[str, Any]], None] | None = None


def executor_for_installation(installation: dict[str, Any]) -> Executor:
    host = str(installation.get("host", "localhost"))
    return SubprocessExecutor() if host in {"localhost", "127.0.0.1", "::1"} else SSHExecutor(host)


def destination_for(component, installation, action):
    """The installation with the host, release root and lock path of the action's recipe."""
    def recipe(name):
        value = component.get(name)
        return value if isinstance(value, dict) else {}

    deployment = recipe("deployment_recipe")
    own = recipe({"adopt": "adoption_recipe", "recover": "recovery_recipe"}.get(action, "deployment_recipe"))
    selected = {"lock_path": own.get("lock_path") or deployment.get("lock_path")}
    for key in ("host", "release_root"):
        selected[key] = own.get(key) or (deployment.get(key) if action == "recover" else None)
    return {**installation, **{key: str(value) for key, value in selected.items() if value}}


def executor_for_component(component: dict[str, Any], installation: dict[str, Any], fallback: Executor | None = None,
                           *, action: str | None = None) -> Executor:
    destination = destination_for(component, installation, action)
    own_host = str(destination.get("host", "localhost")) == str(installation.get("host", "localhost"))
    return fallback if own_host and fallback else executor_for_installation(destination)


def observed_run(executor, argv):
    return {"argv": argv, "output_digest": text_digest(executor.run(argv))}


def _present(path):
    return path.exists() or path.is_symlink()


def _path_digest(path):
    return tree_digest(path) if path.is_dir() and not path.is_symlink() else digest([_entry(path, "")])


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _capture_outputs(component):
    declared = component.get("build_outputs", [])
    refuse_component(component, not isinstance(declared, list),
                     "build_outputs must be a list of repository-relative paths", UnsupportedAdapter)
    repo = Path(component["repository"]).resolve()
    names = [item.get("path") if isinstance(item, dict) else item for item in declared]
    refuse_component(component, not all(map(is_repository_path, names)),
                     "build_outputs must contain safe relative paths", UnsupportedAdapter)
    outputs = {}
    for name in names:
        name = str(Path(name))
        refuse_component(component, not _present(repo / name), f"declared build output is missing: {name}")
        outputs[name] = {"path": name, "digest": _path_digest(repo / name)}
    return list(outputs.values())


def _copy_output(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    _remove(destination)
    if source.is_symlink():
        private_files.make_link(private_files.read_link(source), destination)
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination)


def _archive_source(component, destination, outputs):
    label, commit, repo = component["id"], component["source_commit"], Path(component["repository"])
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    for child in destination.iterdir():
        _remove(child)
    try:
        archive = subprocess.check_output(["git", "-C", str(repo), "archive", commit])
    except subprocess.CalledProcessError as exc:
        raise ReleaseError(f"cannot archive {label} at {commit}") from exc
    subprocess.run(["tar", "-x", "-f", "-", "-C", str(destination)], input=archive, check=True)
    for output in outputs:
        refuse(not isinstance(output, dict) or any(not isinstance(output.get(key), str) for key in ("path", "digest")),
               f"{label}: build output evidence is invalid")
        name, source = output["path"], repo.resolve() / output["path"]
        refuse(not _present(source), f"{label}: declared build output disappeared before staging: {name}")
        refuse(_path_digest(source) != output["digest"], f"{label}: build output changed after build: {name}")
        _copy_output(source, destination / name)
    return {"artifact": str(destination), "source_commit": commit, "tree_digest": tree_digest(destination)}


def _staged(component, context):
    """The staged artifact and its recorded tree digest."""
    label, artifact = component["id"], context.artifact_root / component["id"]
    refuse(not artifact.is_dir(), f"{label}: stage the immutable artifact before deployment")
    recorded = ((context.stage_evidence or {}).get(label) or {}).get("tree_digest")
    refuse(not recorded, f"{label}: staged artifact evidence is missing from the durable record")
    refuse(tree_digest(artifact) != recorded, f"{label}: staged artifact changed after its recorded stage evidence")
    return artifact, recorded


def _transfer(component, context, artifact, release, what):
    executor = context.executor
    executor.run(["test", "!", "-e", release])
    executor.run(["mkdir", "-p", release])
    refuse(not hasattr(executor, "copy_tree"), f"{component['id']}: executor cannot transfer {what} artifact")
    executor.copy_tree(artifact, Path(release))


def _check_transfer(context, artifact, release, expected):
    refuse(context.executor.tree_digest(Path(release)) != expected,
           f"artifact transfer changed {artifact} before runtime assembly")


def _expand(text, component, context, release, artifact):
    adoption = component.get("adoption")
    agents = adoption.get("agents", []) if isinstance(adoption, dict) else []
    values = {"component": component["id"], "source_commit": component["source_commit"],
              "plan_digest": context.plan["plan_digest"], "release": release, "artifact": artifact,
              "agents": ",".join(sorted(agents))}
    text = str(text)
    for name, value in values.items():
        text = text.replace(f"{{{name}}}", value)
    return text


def _recipe_argv(component, context, recipe, field, release, artifact):
    raw = recipe.get(field)
    refuse(not isinstance(raw, list) or not raw or any(not isinstance(item, (str, int, float)) for item in raw),
           f"{component['id']}: recipe.{field} must be a non-empty argv list", UnsupportedAdapter)
    argv = [_expand(item, component, context, release, artifact) for item in raw]
    refuse(not SHELL_SYNTAX.isdisjoint(argv),
           f"{component['id']}: recipe.{field} must contain direct argv, not shell syntax", UnsupportedAdapter)
    return argv


def _check_bound_experiences(component, context, receipt):
    from .experience_binding import contract_format, dataset_marker, expected_receipt
    executor, selected = context.executor, component["experience_binding"]

    def read(path):
        return json.loads(executor.read_file(Path(path)))

    expected = expected_receipt(context.plan, component)
    refuse(receipt.get("experience_binding") != expected, "adoption receipt is missing the exact experience binding receipt")
    refuse(read(selected["receipt_path"]) != expected, "experience binding receipt changed or belongs to another plan")
    refuse(executor.run(["readlink", "-f", expected["binding_path"]]).strip() != selected["dataset_path"],
           "experience binding target changed")
    marker = read(Path(selected["dataset_path"]).parent / "dataset.json")
    contract = Path(selected["source_view"], "experiences/contract.json")
    session_format = contract_format(read(contract), component["id"], "unsupported installed experience contract")
    refuse(marker != dataset_marker(selected, session_format), "experience dataset marker changed")
    refuse(executor.file_digest(contract) != "sha256:" + selected["contract_sha256"], "installed experience contract changed")


def _observe_receipt(component, context, recipe, operation, release, **more):
    """more are the fields that this operation's receipt needs beside the common ones."""
    label = component["id"]
    refuse("receipt_path" not in recipe, f"{label}: receipt_path is required for effect verification", UnsupportedAdapter)
    path = _expand(recipe["receipt_path"], component, context, release, release)
    try:
        receipt = json.loads(context.executor.read_file(Path(path)))
    except (OSError, ValueError, ReleaseError) as exc:
        raise ReleaseError(f"{label}: effect receipt is missing or invalid: {path}") from exc
    refuse(not isinstance(receipt, dict), f"{label}: effect receipt is not an object: {path}")
    expected = {"schema_version": 1, "operation": operation, "release_id": context.plan["release_id"],
                "plan_digest": context.plan["plan_digest"], "component": label,
                "source_commit": component["source_commit"], "outcome": "succeeded", "release": release, **more}
    differing = ", ".join(key for key, value in expected.items() if receipt.get(key) != value)
    refuse(differing, f"{label}: effect receipt is not bound to this {operation} action ({differing})")
    if component.get("experience_binding") and operation == "adopt":
        _check_bound_experiences(component, context, receipt)
    return {"receipt": path, "receipt_digest": context.executor.file_digest(Path(path)), "receipt_fields": expected}


def _run_recipe(component, context, recipe, operation, release, field="command", **more):
    argv = _recipe_argv(component, context, recipe, field, release, release)
    output = context.executor.run(argv)
    return {"command": argv, "command_output_digest": text_digest(output),
            **_observe_receipt(component, context, recipe, operation, release, **more)}


class Adapter:
    name = "base"
    categories = frozenset()
    runtime = False

    def validate(self, component, installation):
        if component["category"] not in self.categories:
            raise UnsupportedAdapter(f"adapter {self.name} cannot handle {component['category']}: {component['id']}")

    def _run_declared(self, component, field):
        results = []
        for command in component.get(field, []):
            if isinstance(command, dict):
                command = command.get("command")
                refuse_component(component, not isinstance(command, list), f"{field} command must be a direct argv list")
            argv = [str(item) for item in command] if isinstance(command, list) else shlex.split(str(command))
            refuse_component(component, not argv or not SHELL_SYNTAX.isdisjoint(argv),
                             f"{field} must contain direct argv commands, not shell pipelines")
            result = subprocess.run(argv, cwd=component["repository"], text=True, capture_output=True, check=False)
            refuse_component(component, result.returncode, f"declared {field} command failed: {argv[0]}")
            results.append({"argv": argv, "returncode": 0, "stdout_digest": text_digest(result.stdout),
                            "stderr_digest": text_digest(result.stderr)})
        return results

    def _verify_source(self, component):
        def git(*args):
            return subprocess.run(["git", "-C", str(Path(component["repository"])), *args],
                                  text=True, capture_output=True, check=False)

        status = git("status", "--porcelain")
        if status.returncode or status.stdout.strip() or component.get("dirty"):
            raise ReleaseError(f"component {component['id']} repository is dirty; clean it before release checks/build")
        if git("rev-parse", "HEAD").stdout.strip() != component["source_commit"]:
            raise ReleaseError(f"component {component['id']} source commit changed; re-plan and retest")

    def inspect(self, component, context):
        return {"adapter": self.name, "component": component["id"], "runtime": self.runtime}

    def check(self, component, context):
        self.validate(component, context.installation_config)
        self._verify_source(component)
        return {"checked": True, "source_commit": component["source_commit"], "repository": str(Path(component["repository"])),
                **{field: self._run_declared(component, field) for field in ("tests", "checks")}}

    def _build(self, component):
        self._verify_source(component)
        return {"source_commit": component["source_commit"], "build": self._run_declared(component, "build"),
                "build_outputs": _capture_outputs(component)}

    def build(self, component, context):
        return {"built": bool(component.get("build")), **self._build(component)}

    def stage(self, component, context):
        built = (context.build_evidence or {}).get(component["id"]) or {}
        return _archive_source(component, context.artifact_root / component["id"], built.get("build_outputs", []))

    def deploy(self, component, context):
        return {"deployed": False, "reason": "source publication is separate from runtime deployment"}

    def deploy_group(self, components, context):
        refuse(len(components) != 1, f"{self.name}: grouped deployment is not implemented for this adapter", UnsupportedAdapter)
        return self.deploy(components[0], context)

    def adopt(self, component, context):
        return {"adopted": False, "reason": "no explicit adoption selection"}

    def recover(self, component, context):
        return {"recovered": False, "reason": "component has no runtime effect to recover"}

    def _postconditions(self, component, context, action):
        """Proof that the interrupted action took effect; a ReleaseError says why there is none."""
        raise ReleaseError(f"{self.name} cannot inspect the {action} effect safely")

    def reconcile(self, component, context, action, before):
        try:
            return {"already_succeeded": True, "safe_to_retry": False, **self._postconditions(component, context, action)}
        except ReleaseError as exc:
            return {"safe_to_retry": False, "observed": before, "reason": str(exc)}


def _check_landed(context, release, expected, what):
    refuse(context.executor.tree_digest(Path(release)) != expected, f"{what} does not match recorded stage evidence")


class DocumentationAdapter(Adapter):
    name = "documentation"
    categories = frozenset({"documentation"})


class SourceLibraryAdapter(Adapter):
    name = "source-library"
    categories = frozenset({"library"})


class ImmutablePackageAdapter(Adapter):
    name = "immutable-package"
    categories = frozenset({"role", "plugin"})

    def build(self, component, context):
        return {"built": True, "kind": component["category"], **self._build(component)}

    def adopt(self, component, context):
        selection, recipe = component.get("adoption"), component.get("adoption_recipe")
        if not selection:
            return {"adopted": False, "reason": "component has no selected agents"}
        label = component["id"]
        refuse(not isinstance(selection, dict) or not selection.get("agents"),
               f"{label}: adoption must name selected agents explicitly")
        refuse(not isinstance(recipe, dict),
               f"{label}: canonical publication/adoption requires an explicit adoption_recipe", UnsupportedAdapter)
        artifact, expected = _staged(component, context)
        root = recipe.get("release_root")
        refuse(not isinstance(root, str) or not root,
               f"{label}: adoption_recipe.release_root is required for destination transfer", UnsupportedAdapter)
        release = str(Path(root, context.plan["release_id"], label))
        _transfer(component, context, artifact, release, "package")
        _check_transfer(context, artifact, release, expected)
        agents = sorted(selection["agents"])
        return {"adopted": True, "package": label, "agents": agents, "source_commit": component["source_commit"],
                "artifact": release, "artifact_digest": expected,
                "effect": "canonical publication/adoption command completed and receipt verified",
                **_run_recipe(component, context, recipe, "adopt", release, artifact_digest=expected, agents=agents)}

    def _postconditions(self, component, context, action):
        if action != "adopt":
            return super()._postconditions(component, context, action)
        recipe, selection = component.get("adoption_recipe"), component.get("adoption")
        refuse(not isinstance(recipe, dict), "adoption has no inspectable receipt recipe")
        with explained("adoption artifact is not verified", KeyError):
            _, expected = _staged(component, context)
            release = str(Path(str(recipe["release_root"]), context.plan["release_id"], component["id"]))
            _check_landed(context, release, expected, "adopted artifact on destination")
        agents = sorted(selection.get("agents", [])) if isinstance(selection, dict) else []
        with explained("adoption receipt is not verified", OSError):
            receipt = _observe_receipt(component, context, recipe, "adopt", release, artifact_digest=expected, agents=agents)
        return {"receipt_verified": receipt, "reason": "adoption receipt already exists"}


class IndependentEngineAdapter(Adapter):
    name = "independent-engine"
    categories = frozenset({"engine", "outreach"})
    runtime = True

    def validate(self, component, installation):
        super().validate(component, installation)
        check_engine_recipe(component.get("id"), component.get("deployment_recipe"))
        local_integration.validate_component(component, installation)

    def _verify_source(self, component):
        if local_integration.is_local(component):
            local_integration.verify_frozen(component)
        else:
            super()._verify_source(component)

    @staticmethod
    def _release(component, context):
        return str(Path(component["deployment_recipe"]["release_root"], context.plan["release_id"]))

    @staticmethod
    def _verify_runtime(component, context, release):
        return {result: observed_run(context.executor, _recipe_argv(
                    component, context, component["deployment_recipe"], field, release, release))
                for result, field in (("health_verified", "health_command"), ("runtime_identity", "inspect_command"))}

    def inspect(self, component, context):
        self.validate(component, context.installation_config)
        recipe, release = component["deployment_recipe"], self._release(component, context)
        return {"adapter": self.name, "service": recipe["service"], "health": recipe["health"],
                "host_source": recipe.get("host", "recipe"),
                "inspect": observed_run(context.executor,
                                        _recipe_argv(component, context, recipe, "inspect_command", release, ""))}

    def build(self, component, context):
        self.validate(component, context.installation_config)
        built = self._build(component)
        return {"built": True, "check_notes": component.get("check_notes", []), "build": built.pop("build"), **built}

    def stage(self, component, context):
        if local_integration.is_local(component):
            local_integration.verify_frozen(component)
        return super().stage(component, context)

    def deploy(self, component, context):
        self.validate(component, context.installation_config)
        recipe, release = component["deployment_recipe"], self._release(component, context)
        artifact, expected = _staged(component, context)
        if local_integration.is_local(component):
            local_integration.verify_frozen(component)  # once more, right before the first effect
        if local_integration.placement_enabled(component):
            artifact_placement.place(context.executor, artifact, recipe["release_root"], context.plan["release_id"])
        else:
            _transfer(component, context, artifact, release, "staged engine")
        _check_transfer(context, artifact, release, expected)
        receipt = _run_recipe(component, context, recipe, "deploy", release, field="deploy_command", artifact_digest=expected)
        return {"deployed": True, **{key: recipe[key] for key in ("service", "health", "backup")},
                "configuration": "preserve recipe-declared private configuration; values never enter the record",
                "release": release, "receipt_verified": receipt, **self._verify_runtime(component, context, release)}

    def _postconditions(self, component, context, action):
        landed = "engine release artifact"
        if action == "deploy":
            release = self._release(component, context)
            with explained("engine deployment postconditions are not verified", OSError):
                _, expected = _staged(component, context)
                _check_landed(context, release, expected, landed)
                receipt = _observe_receipt(component, context, component["deployment_recipe"], "deploy", release,
                                           artifact_digest=expected)
                return {"receipt_verified": receipt, **self._verify_runtime(component, context, release),
                        "reason": "engine receipt, health and identity postconditions verified"}
        refuse(action != "recover", f"independent engine has no {action} reconciliation postcondition")
        recipe = component.get("recovery_recipe")
        refuse(not isinstance(recipe, dict), "recovery has no receipt-backed postcondition")
        release = self._release(component, context)
        with explained("engine artifact is not verified", OSError):
            _check_landed(context, release, _staged(component, context)[1], landed)
        with explained("recovery receipt is not verified", OSError):
            receipt = _observe_receipt(component, context, recipe, "recover", release)
        return {"receipt_verified": receipt, "reason": "recovery receipt already exists"}

    def recover(self, component, context):
        recipe = component.get("recovery_recipe")
        refuse(not isinstance(recipe, dict),
               f"{component['id']}: independent engine recovery requires an explicit recovery_recipe", UnsupportedAdapter)
        receipt = _run_recipe(component, context, recipe, "recover", self._release(component, context))
        return {"recovered": True, "receipt_verified": receipt}


_ADAPTERS = {kind.name: kind for kind in (
    SourceLibraryAdapter, DocumentationAdapter, ImmutablePackageAdapter, IndependentEngineAdapter)}


def adapter_for(component: dict[str, Any]) -> Adapter:
    name = component.get("adapter")
    refuse_component(component, not isinstance(name, str) or name not in _ADAPTERS,
                     f"adapter recipe {name!r} is not registered", UnsupportedAdapter)
    return _ADAPTERS[name]()
