import hashlib
import importlib
import importlib.metadata as metadata
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlparse

FIRST_PARTY = re.compile(r"qorqut-")
config = json.loads(Path(sys.argv[1]).read_text())
wheels = config["wheels"]
wheel_directory = Path(config["wheel_directory"]).resolve()
prefix = Path(sys.prefix).resolve()
version = sys.version.split()[0]
failures, checked = [], {}
fail = failures.append


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def inside(path, parent):
    return path == parent or parent in path.parents


def check_interpreter():
    if prefix != Path(config["environment"]).resolve():
        fail(f"the interpreter belongs to {prefix}, not to the environment {config['environment']}")
    if sys.prefix == sys.base_prefix:
        fail("the interpreter is not a virtual environment")
    if not sys.flags.isolated:
        fail("the probe did not run isolated (-I)")
    if version != config["python"]:
        fail(f"the interpreter is Python {version}, the receipt records {config['python']}")
    try:
        lines = (prefix / "pyvenv.cfg").read_text().splitlines()
        settings = {key.strip(): value.strip().lower() for key, _, value in (line.partition("=") for line in lines)}
        if settings.get("include-system-site-packages") == "true":
            fail("the environment includes the system site-packages")
    except OSError:
        fail("the environment has no pyvenv.cfg")
    bases = {Path(sys.base_prefix).resolve(), Path(sys.base_exec_prefix).resolve()}
    for entry in sys.path:
        path = Path(entry).resolve()
        standard = any(inside(path, base) for base in bases) and not {"site-packages", "dist-packages"} & set(path.parts)
        if not (inside(path, prefix) or standard):
            fail(f"sys.path entry outside the environment: {entry}")


def check_origin(name, distribution, wheel):
    text = distribution.read_text("direct_url.json")
    if text is None:
        if FIRST_PARTY.match(name):
            fail(f"{name} has no direct-URL record: it was not installed from a local wheel file")
        return
    origin = json.loads(text)
    url = urlparse(origin.get("url", ""))
    if wheel is None:
        fail(f"{name} has a direct-URL origin ({origin.get('url')}) that no receipt wheel explains")
    elif "vcs_info" in origin or "dir_info" in origin or url.scheme != "file":
        fail(f"{name} was installed from a direct-URL origin that is not a local wheel file: {origin.get('url')}")
    elif Path(unquote(url.path)).resolve() != wheel_directory / wheel["file"]:
        fail(f"{name} was installed from {unquote(url.path)}, not from the receipt wheel {wheel['file']}")
    else:
        recorded = origin.get("archive_info", {}).get("hashes", {}).get("sha256")
        if recorded is not None and recorded != wheel["sha256"]:
            fail(f"{name} records archive SHA-256 {recorded}, the receipt wheel has {wheel['sha256']}")


def check_distributions():
    installed = {}
    for distribution in metadata.distributions():
        if distribution.metadata["Name"]:
            installed.setdefault(canonical(distribution.metadata["Name"]), []).append(distribution)
    for name, group in sorted(installed.items()):
        if len(group) > 1:
            fail(f"{name} is installed {len(group)} times")
        distribution, wheel = group[0], wheels.get(name)
        if FIRST_PARTY.match(name) and wheel is None:
            fail(f"first-party distribution {name} {distribution.version} is not recorded for this environment")
        check_origin(name, distribution, wheel)
    for name in sorted(set(wheels) - set(installed)):
        fail(f"receipt wheel {name} {wheels[name]['version']} is not installed in this environment")
    return installed


def check_files(name, wheel, distribution):
    if distribution.version != wheel["version"]:
        fail(f"{name} is installed as version {distribution.version}, the receipt wheel is {wheel['version']}")
    missing, changed, outside = [], [], []
    members = wheel["members"]
    for member, expected in members.items():
        location = Path(distribution.locate_file(member))
        try:
            actual = hashlib.sha256(location.read_bytes()).hexdigest()
        except OSError:
            missing.append(member)
            continue
        if actual != expected:
            changed.append(member)
        if not inside(location.resolve(), prefix):
            outside.append(member)
    for what, names in (("missing from the installation", missing), ("different from the wheel", changed),
                        ("located outside the environment", outside)):
        if names:
            more = f" (and {len(names) - 8} more)" if len(names) > 8 else ""
            fail(f"{name}: {len(names)} wheel file(s) {what}: {', '.join(sorted(names)[:8])}{more}")

    def verified(python):
        return (sum(member.endswith(".py") is python for member in members)
                - sum(member.endswith(".py") is python for member in missing + changed))

    checked[name] = {"version": distribution.version, "wheel": wheel["file"], "python_files_verified": verified(True),
                     "resource_files_verified": verified(False), "imported": []}


def check_imports():
    owned = set()
    for name, wheel in sorted(wheels.items()):
        for top in wheel["top_level"]:
            owned.add(top)
            try:
                module = importlib.import_module(top)
            except BaseException as error:
                fail(f"{name}: importing {top} failed: {type(error).__name__}: {error}")
                continue
            locations = [module.__file__] if getattr(module, "__file__", None) else list(getattr(module, "__path__", []))
            if not locations or not all(inside(Path(location).resolve(), prefix) for location in locations):
                fail(f"{name}: {top} was imported from outside the environment: {locations}")
            elif name in checked:
                checked[name]["imported"].append(top)
    for module_name, module in tuple(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if module_name.split(".")[0] in owned and path and not inside(Path(path).resolve(), prefix):
            fail(f"module {module_name} was imported from outside the environment: {path}")


check_interpreter()
installed = check_distributions()
for name, wheel in sorted(wheels.items()):
    if name in installed:
        check_files(name, wheel, installed[name][0])
check_imports()
print(json.dumps({"interpreter": sys.executable, "python": version, "prefix": str(prefix), "distributions": checked,
                  "failures": failures}))
