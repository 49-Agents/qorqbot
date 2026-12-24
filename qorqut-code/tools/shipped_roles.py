#!/usr/bin/env python3
"""Write the shipped-role list: every ``role.yaml`` the release ships or once shipped, by role id, version and SHA-256.

    python3 qorqut-code/tools/shipped_roles.py --write       # rewrite app/qorqut/migration/shipped_roles.json
    python3 qorqut-code/tools/shipped_roles.py                # print the same list, without writing it
    python3 qorqut-code/tools/shipped_roles.py REVISION       # print the list built from another commit

The update keeps what the owner changed in a role. To tell a role the release shipped from one the owner changed, it
compares the ``role.yaml`` inside the stored package with this list: a hash on the list means the release made the file.
The list is a union and is never shortened: it keeps every entry already on it and adds each ``role.yaml`` of the
revision's Git history and of the working tree. So a manager changes a role.yaml, runs ``--write`` before committing,
and the new file is listed together with the old one; a change that is not committed yet is seen, and no entry is lost.
A test fails when a ``role.yaml`` of the current native role folder is missing from the list
(``qorqut-code/app/tests/test_role_carry.py``).
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

# The folders that held shipped role packages, old and new. A role.yaml outside them is not part of a release.
ROLE_FOLDERS = (
    "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles",
    "qorqut-roles/agent-roles/roles",
)
LIST_PATH = "qorqut-code/app/qorqut/migration/shipped_roles.json"
RETIRED_ROLE_IDS = frozenset({"global-worker"})

SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
ID_LINE = re.compile(r"^id: *([^'\"\s#]+) *$", re.MULTILINE)
VERSION_LINE = re.compile(r"^version: *([^'\"\s#]+) *$", re.MULTILINE)


def _git(repository, *arguments, text=True):
    return subprocess.run(["git", "-C", str(repository), *arguments], check=True, capture_output=True, text=text).stdout


def _sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def role_files(repository, revision):
    """``{blob: path}`` of every ``role.yaml`` in the history of ``revision``, in the shipped role folders.

    ``--full-history`` keeps files that came in through a merge side branch; the plain listing skips them.
    """
    listing = _git(repository, "rev-list", "--objects", "--full-history", revision, "--", *ROLE_FOLDERS)
    files = {}
    for line in listing.splitlines():
        sha, _, path = line.partition(" ")
        if path.endswith("/role.yaml"):
            files[sha] = path
    return files


def _shipped_role(data, name):
    """One list entry for the bytes of one ``role.yaml``; ``ValueError`` naming the file when it breaks the role schema."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"The role file {name} is not UTF-8 text.") from None
    ids, versions = ID_LINE.findall(text), VERSION_LINE.findall(text)
    if len(ids) != 1 or len(versions) != 1:
        raise ValueError(f"The role file {name} does not have exactly one id line and one version line.")
    if not SEMVER.fullmatch(versions[0]):
        raise ValueError(f"The role file {name} has the version {versions[0]}, not MAJOR.MINOR.PATCH.")
    return {"id": ids[0], "version": versions[0], "sha256": _sha256(data)}


def listed_roles(target):
    """The entries already on the list at ``target``; a missing list contributes none."""
    try:
        return json.loads(Path(target).read_text(encoding="utf-8"))["roles"]
    except FileNotFoundError:
        return []


def history_roles(repository, revision):
    """The entries of every ``role.yaml`` in the history of ``revision``."""
    return [_shipped_role(_git(repository, "cat-file", "blob", blob, text=False), f"{path} ({blob})")
            for blob, path in role_files(repository, revision).items()]


def working_tree_roles(repository):
    """The entries of every ``role.yaml`` that stands in the shipped role folders of the working tree, committed or not."""
    return [_shipped_role(path.read_bytes(), str(path.relative_to(repository)))
            for folder in ROLE_FOLDERS for path in sorted((Path(repository) / folder).glob("*/role.yaml"))]


def entries(repository, revision="HEAD"):
    """The list value: the union of the entries already on the list, of the revision's history and of the working tree,
    sorted by id, version and hash. No entry is ever dropped."""
    roles = {}
    for role in listed_roles(Path(repository) / LIST_PATH):
        if role["id"] not in RETIRED_ROLE_IDS:
            roles.setdefault(role["sha256"], role)
    for role in history_roles(repository, revision) + working_tree_roles(repository):
        if role["id"] not in RETIRED_ROLE_IDS:
            roles.setdefault(role["sha256"], role)
    ordered = sorted(roles.values(), key=lambda role: (role["id"], tuple(int(part) for part in role["version"].split(".")), role["sha256"]))
    return {"schema_version": 1, "roles": ordered}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("revision", nargs="?", default="HEAD", help="the commit whose history is listed (default HEAD)")
    parser.add_argument("--repository", default=".", help="the checkout to list (default the current folder)")
    parser.add_argument("--write", action="store_true", help=f"write {LIST_PATH} instead of printing the list")
    args = parser.parse_args(argv)
    value = entries(args.repository, args.revision)
    text = json.dumps(value, indent=2) + "\n"
    if args.write:
        target = Path(args.repository) / LIST_PATH
        target.write_text(text)
        print(f"{target}: {len(value['roles'])} entries")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
