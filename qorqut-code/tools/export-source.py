#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

try:
    from qorqut_system import private_files
except ImportError:  # a checkout with nothing installed
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "qorqut-system" / "src"))
    from qorqut_system import private_files

# The same helper the host ships, run from its bytes so that no bytecode cache is written.
_SNAPSHOT = Path(__file__).resolve().parents[1] / "app/qorqut/source_snapshot.py"
_snapshot = importlib.util.module_from_spec(importlib.util.spec_from_file_location("qorqut_source_snapshot", _SNAPSHOT))
exec(compile(_SNAPSHOT.read_bytes(), str(_SNAPSHOT), "exec"), _snapshot.__dict__)

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
COMMIT = re.compile(r"[0-9a-fA-F]{40}\Z")
KEYS = {"name", "repository", "commit", "destination"}


class ExportError(Exception):
    pass


def git(repository, *args, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
    """A Popen of git that ignores ambient GIT_* settings and never prompts, fetches, locks or follows replace refs."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.Popen(["git", "-C", str(repository), *args], stdout=stdout, stderr=stderr, env=env)


def run_git(repository, *args):
    process = git(repository, *args)
    out, err = process.communicate()
    if process.returncode:
        raise ExportError(f"git {args[0]} failed: {err.decode(errors='replace').strip()}")
    return out.decode(errors="surrogateescape").strip()


def load_manifest(path):
    try:
        manifest = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ExportError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != 1 or set(manifest) != {"format", "components"}:
        raise ExportError('manifest must be {"format": 1, "components": [...]}')
    components = manifest["components"]
    if not isinstance(components, list) or not components:
        raise ExportError("manifest needs at least one component")
    names, destinations, result = set(), set(), []
    for item in components:
        if not isinstance(item, dict) or set(item) != KEYS or not all(isinstance(item[key], str) for key in KEYS):
            raise ExportError(f"each component needs exactly these string fields: {sorted(KEYS)}")
        name, commit, repository = item["name"], item["commit"], item["repository"]
        if not NAME.match(name) or name in names:
            raise ExportError(f"invalid or duplicate component name: {name!r}")
        names.add(name)
        if not COMMIT.match(commit):
            raise ExportError(f"{name}: commit must be a full 40-character hexadecimal id")
        destination = clean_destination(name, item["destination"])
        if destination in destinations:
            raise ExportError(f"{name}: duplicate destination {destination}")
        destinations.add(destination)
        if not os.path.isabs(repository) or "\0" in repository:
            raise ExportError(f"{name}: repository must be an absolute local path")
        result.append({"name": name, "repository": repository, "commit": commit.lower(), "destination": destination})
    return result


def _unsafe(parts):
    return any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)


def clean_destination(name, value):
    if value.startswith("/") or "\\" in value or any(ord(c) < 32 for c in value) or _unsafe(value.split("/")):
        raise ExportError(f"{name}: unsafe destination {value!r}")
    return value


def locate(component):
    """(resolved repository root, the work tree and git folders an output must stay out of)."""
    name, repository = component["name"], Path(component["repository"])
    if not repository.is_dir():
        raise ExportError(f"{name}: repository is not a directory")
    repository = repository.resolve()

    def folder(*args):
        return Path(run_git(repository, "rev-parse", *args)).resolve()

    try:
        bare = run_git(repository, "rev-parse", "--is-bare-repository") == "true"
        git_dir = folder("--absolute-git-dir")
        common = folder("--path-format=absolute", "--git-common-dir")
        top = None if bare else folder("--show-toplevel")
    except ExportError as exc:
        raise ExportError(f"{name}: not a Git repository: {exc}") from exc
    if (git_dir if bare else top) != repository:
        raise ExportError(f"{name}: repository must be the root of a Git repository")
    return repository, [path for path in (top, git_dir, common) if path]


def verify_commit(component, repository):
    """The tree id of the component's commit."""
    name, commit = component["name"], component["commit"]
    process = git(repository, "cat-file", "-t", commit)
    out = process.communicate()[0]
    if process.returncode or out.decode().strip() != "commit":
        raise ExportError(f"{name}: {commit} is not a commit in the repository")
    return run_git(repository, "rev-parse", "--verify", f"{commit}^{{tree}}")


def inside(path, parent):
    return path == parent or parent in path.parents


def check_output(output, protected):
    output = Path(os.path.abspath(output))
    if output.is_symlink():
        raise ExportError("output must not be a symbolic link")
    exists = output.exists()
    if exists and (not output.is_dir() or any(output.iterdir())):
        raise ExportError("output exists and is not an empty directory")
    if not exists and not output.parent.is_dir():
        raise ExportError("the parent directory of output must exist")
    final = output.resolve() if exists else output.parent.resolve() / output.name
    if any(inside(final, path) for path in protected):
        raise ExportError("output must not be inside an input repository or Git directory")
    return final


def ensure_directory(root, parts):
    current = root
    for part in parts:
        current = current / part
        with contextlib.suppress(FileExistsError):
            os.mkdir(current, 0o755)
        if current.is_symlink() or not current.is_dir():
            raise ExportError(f"unsafe path component {current.relative_to(root)}")
    return current


def member_path(member):
    parts = member.name.rstrip("/").split("/")
    if member.name.startswith("/") or "\0" in member.name or _unsafe(parts):
        raise ExportError(f"unsafe archive path {member.name!r}")
    return parts


def lexical_link_check(parts, target, component_name):
    if target.startswith("/") or not target or "\0" in target:
        raise ExportError(f"{component_name}: absolute or empty symlink at {'/'.join(parts)}")
    resolved = os.path.normpath("/".join([*parts[:-1], target]))
    if resolved == ".." or resolved.startswith("../"):
        raise ExportError(f"{component_name}: symlink escapes its component at {'/'.join(parts)}")


def extract(component, repository, root):
    name = component["name"]
    with tempfile.TemporaryFile() as errors:
        process = git(repository, "archive", "--format=tar", component["commit"], stderr=errors)
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    parts = member_path(member)
                    if member.isdir():
                        ensure_directory(root, parts)
                        continue
                    if not (member.isreg() or member.issym()):
                        raise ExportError(f"{name}: unsupported archive entry {member.name!r}")
                    parent = ensure_directory(root, parts[:-1])
                    if member.issym():
                        lexical_link_check(parts, member.linkname, name)
                        os.symlink(member.linkname, parent / parts[-1])
                        continue
                    # Created exclusively and never through a link, on every system.
                    mode = 0o755 if member.mode & 0o111 else 0o644
                    with os.fdopen(private_files.create_file(parent, parts[-1], mode=mode), "wb") as handle:
                        shutil.copyfileobj(archive.extractfile(member), handle)
            # Read the tar padding too: closing early can kill git with a broken pipe.
            while process.stdout.read(1 << 20):
                pass
        finally:
            process.stdout.close()
            code = process.wait()
        if code:
            errors.seek(0)
            raise ExportError(f"{name}: git archive failed: {errors.read().decode(errors='replace').strip()}")


def check_nested(component, parent, parent_repository, require_pin=False):
    relative = PurePosixPath(component["destination"]).relative_to(parent["destination"]).as_posix()
    listing = run_git(parent_repository, "ls-tree", "-z", parent["commit"], "--", relative)
    records = [record for record in listing.split("\0") if record]
    meta, _, path = records[0].partition("\t") if len(records) == 1 else ("", "", "")
    if path != relative or not meta.startswith("160000 commit "):
        raise ExportError(f"{component['name']}: {relative} is not a gitlink in {parent['name']}; "
                          "nested components may only fill a gitlink location")
    pinned = meta.split()[2]
    if require_pin and pinned != component["commit"]:
        raise ExportError(f"{component['name']}: {parent['name']} pins {relative} at {pinned}, "
                          f"not the selected {component['commit']}")


def check_location(component, staging):
    location = staging / component["destination"]
    if location.is_symlink() or (location.exists() and (not location.is_dir() or any(location.iterdir()))):
        raise ExportError(f"{component['name']}: gitlink location is not an empty directory")


def verify_links(staging, components):
    owners = sorted(components, key=lambda c: -len(c["destination"].split("/")))
    for directory, names, files in os.walk(staging):
        for path in (Path(directory, entry) for entry in (*names, *files)):
            if path.is_symlink():
                relative = path.relative_to(staging).as_posix()
                owner = next(c for c in owners if relative.startswith(c["destination"] + "/"))
                if not inside(Path(os.path.realpath(path)), (staging / owner["destination"]).resolve()):
                    raise ExportError(f"{owner['name']}: symlink {relative} escapes its component")


def check_sources(manifest_path, require_pins=False):
    """Read-only checks: (components, repositories by name, protected folders, parents-first order, parent by name)."""
    components = load_manifest(manifest_path)
    located, protected, parents = {}, [], {}
    for component in components:
        located[component["name"]], paths = locate(component)
        protected += paths
        component["tree"] = verify_commit(component, located[component["name"]])
    ordered = sorted(components, key=lambda c: len(c["destination"].split("/")))
    for component in ordered:
        above = [other for other in ordered if component["destination"].startswith(other["destination"] + "/")]
        if above:
            parents[component["name"]] = max(above, key=lambda c: len(c["destination"]))
    for component in ordered:
        if parent := parents.get(component["name"]):
            check_nested(component, parent, located[parent["name"]], require_pins)
    return components, located, protected, ordered, parents


def public_text(public, located):
    text = json.dumps(public, indent=2) + "\n"
    if any(str(path) in text for path in located.values()):
        raise ExportError("internal error: a local path reached the public output")
    return text


def _rows(components, *extra):
    return [{key: component[key] for key in ("name", "destination", "commit", "tree", *extra)}
            for component in components]


def check(manifest_path, require_pins=False):
    components, located = check_sources(manifest_path, require_pins)[:2]
    return public_text({"format": 1, "state": "source-checked-not-built",
                        "gitlink_policy": "exact" if require_pins else "override-permitted",
                        "components": _rows(components)}, located)


@contextlib.contextmanager
def staged(final):
    """A sibling folder that is renamed to ``final`` when the block succeeds and removed when it does not."""
    staging = Path(tempfile.mkdtemp(prefix=f".{final.name}.partial-", dir=final.parent))
    try:
        yield staging
        if final.exists():
            final.rmdir()
        os.rename(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def export(manifest_path, output, require_pins=False):
    components, located, protected, ordered, parents = check_sources(manifest_path, require_pins)
    with staged(check_output(output, protected)) as staging:
        os.chmod(staging, 0o755)
        for component in ordered:
            if component["name"] in parents:
                check_location(component, staging)
            root = ensure_directory(staging, component["destination"].split("/"))
            extract(component, located[component["name"]], root)
        verify_links(staging, components)
        for component in components:
            component["snapshot_sha256"] = _snapshot.component_digest(staging, component, components)
        public = {"format": 1, "components": _rows(components, "snapshot_sha256")}
        (staging / "SOURCE-MANIFEST.json").write_text(public_text(public, located))
    return public


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export exact committed source from explicit local Git repositories.")
    parser.add_argument("--manifest", required=True, help="input manifest JSON")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", help="new or empty output directory")
    mode.add_argument("--check-only", action="store_true",
                      help="read-only source selection preflight; print a JSON summary and write nothing")
    parser.add_argument("--require-gitlink-pins", action="store_true",
                        help="require each nested component's commit to equal the gitlink in its parent's selected commit")
    args = parser.parse_args(argv)
    try:
        if args.check_only:
            sys.stdout.write(check(args.manifest, args.require_gitlink_pins))
        else:
            for row in export(args.manifest, args.output, args.require_gitlink_pins)["components"]:
                print(f"{row['name']}  {row['destination']}  {row['commit']}")
    except (ExportError, _snapshot.SnapshotError, OSError, ValueError) as exc:
        print(f"export-source: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
