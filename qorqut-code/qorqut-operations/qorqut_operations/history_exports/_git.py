from datetime import datetime
import os
from pathlib import Path
import re
import stat
import subprocess

from qorqut_operations.errors import DomainError
from qorqut_system import private_files

REF = "refs/heads/history"
FORMAT_KEY, FORMAT_VALUE = "qorqut.historyformat", "1"
OBJECT_ID = re.compile(r"[0-9a-f]{40}")
SETTINGS = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "gc.auto=0", "core.autocrlf=false",
            "protocol.allow=never")
IDENTITY = {f"GIT_{role}_{field}": value for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", "Qorqut History"), ("EMAIL", "history@localhost"))}
PACK_ABOVE_KIB = 256 * 1024


def _failed(message, code="history_git_failed", **details):
    return DomainError(code, message, retryable=True, details=details or None)


def _object_id(result):
    value = result.stdout.decode("ascii", "replace").strip()
    if not OBJECT_ID.fullmatch(value):
        raise _failed("Git returned an invalid object identity")
    return value


class Git:
    """One bare repository. ``guard`` runs before every command and raises when the location was replaced."""

    def __init__(self, directory, *, runner=None, timeout=300, guard=None):
        self.directory = Path(directory)
        self._runner, self._timeout, self._guard = runner or subprocess.run, timeout, guard

    def run(self, *arguments, data=None, stdin=None, allowed=(0,), cwd=None, **variables):
        """``allowed`` lists the accepted exit statuses; None accepts any. With a ``cwd`` Git is not told about this
        repository. ``variables`` go into the environment."""
        if self._guard:
            self._guard()
        # Nothing else is inherited: a GIT_* variable could lead to another repository, index or configuration.
        environment = {name: os.environ[name] for name in ("PATH", "TMPDIR") if name in os.environ}
        environment |= {"LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                        "XDG_CONFIG_HOME": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
                        "GIT_NO_REPLACE_OBJECTS": "1", **IDENTITY}
        if cwd is None:
            environment["GIT_DIR"] = str(self.directory)
        try:
            result = self._runner(
                ["git", *(word for setting in SETTINGS for word in ("-c", setting)), *arguments],
                input=data, stdin=subprocess.DEVNULL if data is None and stdin is None else stdin,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=self._timeout,
                env=environment | variables, cwd=str(cwd or self.directory))
        except (OSError, subprocess.TimeoutExpired) as error:
            raise _failed("Git did not complete the history operation", command=arguments[0],
                          reason=type(error).__name__) from error
        if allowed is not None and result.returncode not in allowed:
            raise _failed("Git failed the history operation", command=arguments[0], returncode=result.returncode,
                          stderr=result.stderr.decode("utf-8", "replace")[:500])
        return result

    def create(self):
        self.run("init", "--bare", "--quiet", "--template=", "--object-format=sha1", "--initial-branch=history",
                 str(self.directory), cwd=self.directory.parent)
        for key, value in ((FORMAT_KEY, FORMAT_VALUE), ("core.logallrefupdates", "false"), ("gc.auto", "0")):
            self.run("config", "--local", key, value)

    def validate(self):
        """Refuses anything but a repository that ``create`` made."""
        problem = self._problem()
        if problem:
            raise DomainError("history_incompatible",
                              "History location is not a compatible Qorqut data-history repository",
                              details={"reason": problem})

    def _problem(self):
        def present(*names):
            return [(self.directory / name).exists() for name in names]

        try:
            mode = self.directory.lstat().st_mode
        except FileNotFoundError:
            return "missing"
        if not stat.S_ISDIR(mode):
            return "not_a_directory"
        if not all(present("HEAD", "objects", "refs", "config")):
            return "not_a_git_directory"
        if any(present("objects/info/alternates", "shallow", "info/grafts")):
            return "depends_on_other_objects"
        shape = self.run("rev-parse", "--is-bare-repository", "--show-object-format", allowed=None)
        if shape.returncode or shape.stdout.split() != [b"true", b"sha1"]:
            return "not_a_bare_sha1_repository"
        head = self.run("symbolic-ref", "-q", "HEAD", allowed=None)
        if head.returncode or head.stdout.strip() != REF.encode():
            return "unexpected_head"
        listed = self.run("config", "--local", "-z", "--list").stdout.decode("utf-8", "replace")
        settings = dict(entry.partition("\n")[::2] for entry in listed.split("\0"))
        if settings.get(FORMAT_KEY) != FORMAT_VALUE:
            return "not_a_qorqut_history_repository"
        if any(key.startswith(("remote.", "include.", "includeif.", "core.worktree")) for key in settings):
            return "has_remote_or_external_configuration"

    def head(self):
        result = self.run("rev-parse", "--verify", "--quiet", REF + "^{commit}", allowed=(0, 1))
        return None if result.returncode else _object_id(result)

    def tree_of(self, commit):
        return _object_id(self.run("rev-parse", commit + "^{tree}"))

    def entries(self, commit):
        """``{path: (mode, blob ID)}``; empty without a commit."""
        found = {}
        if commit:
            listed = self.run("ls-tree", "-r", "-z", "--full-tree", commit).stdout
            for record in filter(None, listed.split(b"\0")):
                about, _, path = record.partition(b"\t")
                mode, kind, oid = about.decode("ascii").split()
                if kind == "blob":
                    found[os.fsdecode(path)] = mode, oid
        return found

    def write_blob(self, *, data=None, stdin=None):
        return _object_id(self.run("hash-object", "-w", "--no-filters", "--stdin", data=data, stdin=stdin))

    def build_tree(self, entries, work_directory):
        with private_files.temporary_folder(work_directory, prefix=".history-index-") as temporary:
            index = str(Path(temporary, "index"))
            if entries:
                lines = [b"%s %s\t%s\0" % (mode.encode(), oid.encode(), os.fsencode(path))
                         for path, (mode, oid) in sorted(entries.items())]
                self.run("update-index", "-z", "--index-info", data=b"".join(lines), GIT_INDEX_FILE=index)
            return _object_id(self.run("write-tree", GIT_INDEX_FILE=index))

    def commit(self, tree, parent, message, timestamp):
        """``timestamp`` is ISO 8601."""
        date = "@%d +0000" % int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
        return _object_id(self.run("commit-tree", tree, *(("-p", parent) if parent else ()), data=message.encode(),
                                   GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))

    def advance(self, commit, expected):
        """Moves the history ref when it still is at ``expected``."""
        code = self.run("update-ref", REF, commit, expected or "0" * 40, allowed=None).returncode
        if code:
            if self.head() != expected:
                raise _failed("History advanced concurrently; retry the snapshot", "history_conflict")
            raise _failed("Git could not update the history reference", command="update-ref", returncode=code)

    def pack_if_needed(self):
        """Compresses loose objects; drops none, not even an unreachable one."""
        counted = self.run("count-objects", "-v").stdout.decode("ascii").splitlines()
        if int(dict(line.split(": ", 1) for line in counted)["size"]) < PACK_ABOVE_KIB:
            return
        before = self.head()
        # Bounded, because it runs beside the live application.
        self.run("-c", "pack.threads=2", "-c", "pack.windowMemory=128m", "repack", "-a", "-d")
        if self.head() != before:
            raise _failed("History changed during packing", "history_conflict")
