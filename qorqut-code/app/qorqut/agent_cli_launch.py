from __future__ import annotations

import inspect
import json
import os

from qorqut_system import programs as _programs

PROVIDERS = ("claude", "codex")
# set in a session to our copy's path; the agent shell's wrapper (bootstrap/preparation.py) compares with it
MARKERS = {"claude": "QORQBOT_MANAGED_CLAUDE", "codex": "QORQBOT_MANAGED_CODEX"}


def _install():
    try:
        from qorqut import agent_cli_install
    except Exception:
        return None
    return agent_cli_install


def _user_environment(environ):
    try:
        native = json.loads(environ.get("QORQUT_NATIVE_USER_ENV") or "{}")
    except ValueError:
        return {}
    return native if isinstance(native, dict) else {}


def managed(provider, environ=None):
    """{"path", "bin_dir", "env", "args"} of our copy when it is the selected one, else None."""
    try:
        return _managed(provider, environ)
    except Exception:
        return None


def _managed(provider, environ):
    install = _install() if provider in PROVIDERS else None
    if install is None:
        return None
    env = os.environ if environ is None else environ

    def describe(path):
        return {"path": path, "env": install.launch_environment(provider), "args": install.launch_arguments(provider)}

    pick = getattr(install, "managed_launch", None)
    if pick is None:
        selected = install.resolve(provider, env)
        found = describe(selected["path"]) if selected and selected.get("source") == "managed" else None
    else:
        found = pick(provider, environ=env) if "environ" in inspect.signature(pick).parameters else pick(provider)
        if found is not None and found.get("source", "managed") != "managed":
            found = None
    if found is None:
        # a process inside our session may lack the folder variable; the session's marker still names the copy
        marked = env.get(MARKERS[provider])
        if not (isinstance(marked, str) and os.path.isabs(marked) and os.path.isfile(marked)
                and os.access(marked, os.X_OK)):
            return None
        found = describe(marked)
    path = found["path"]
    return {"path": path, "bin_dir": os.path.dirname(path), "env": dict(found.get("env") or {}),
            "args": list(found.get("args") or [])}


def executable(provider, default=None, environ=None):
    found = managed(provider, environ)
    return default if found is None else found["path"]


def owner_variables(environ=None) -> dict:
    """{name: value or None (unset)} to give a client in place of the service's own, so it uses the owner's sign-in.

    PATH is left to `search_environment`."""
    native = _user_environment(os.environ if environ is None else environ)
    return {name: value for name, value in native.items()
            if isinstance(name, str) and name not in ("", "PATH") and isinstance(value, str | None)}


def _joined(*paths):
    return os.pathsep.join(dict.fromkeys(folder for text in paths for folder in (text or "").split(os.pathsep)
                                         if folder))


def search_environment(session_env=None):
    try:
        from qorqut.connectors import _probe_environment
        base = _probe_environment()
    except Exception:
        base = dict(os.environ)
    return {**base, "PATH": _joined((session_env or {}).get("PATH"), base.get("PATH"))}


def session_path(session_env=None) -> str:
    """PATH of a managed session: shipped programs first, or a Mac without developer tools gets the system's git stub."""
    try:
        from qorqut import native_paths
        root = native_paths.folder_root()
    except Exception:
        root = None
    shipped = root / "runtime" / "native" / "bin" if root is not None else None
    return _joined(str(shipped) if shipped and shipped.is_dir() else None,
                   search_environment(session_env).get("PATH"))


def locate(provider, session_env=None):
    own = executable(provider, None)
    if own and os.access(own, os.X_OK):
        return own
    search = search_environment(session_env)
    install = _install()
    if install is None:
        import shutil
        return shutil.which(provider, path=search.get("PATH"))
    try:
        chosen = install.resolve(provider, search)
    except Exception:
        return None
    path = chosen.get("path") if isinstance(chosen, dict) else None
    return path if path and os.access(path, os.X_OK) else None


def for_executable(provider, path, environ=None):
    try:
        found = managed(provider, environ)
        if found is not None and os.path.isabs(str(path)) and os.path.samefile(found["path"], path):
            return {"args": list(found["args"]), "env": dict(found["env"])}
    except Exception:
        pass
    return {"args": [], "env": {}}


def session_environment(env, environ=None, *, plain=False):
    """A copy of `env` for a new session, with our copies first on PATH.

    `plain` is the owner's own shell: only a Claude launcher folder, so no updater variables reach their own CLI."""
    try:
        return _session_environment(dict(env), os.environ if environ is None else environ, plain)
    except Exception:
        return dict(env)


def _session_environment(result, source, plain):
    chosen = {provider: found for provider in PROVIDERS
              if (found := managed(provider, source)) is not None and (provider == "claude" or not plain)}
    if not chosen:
        return result
    folders = (_launchers(chosen, source) if plain
               else list(dict.fromkeys(found["bin_dir"] for found in chosen.values())))
    if not folders:
        return result
    base = result.get("PATH")
    if base is None:
        base = _user_environment(source).get("PATH")
        if not isinstance(base, str):
            base = source.get("PATH", os.defpath)
    result["PATH"] = os.pathsep.join([*folders, base])
    if not plain:
        result.update({MARKERS[provider]: found["path"] for provider, found in chosen.items()})
    return result


def _launchers(chosen, source):
    """Refresh `<folder>/tools/launchers/<provider>`; [folder], or [] when that cannot be done."""
    root = source.get("QORQUT_FOLDER_ROOT")
    if not root or not os.path.isabs(root):
        return []
    folder = os.path.join(root, "tools", "launchers")
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        for provider, found in chosen.items():
            settings = [f"{name}={_programs.quote(value)}" for name, value in found["env"].items()]
            words = [*(["env", *settings] if settings else []),
                     *map(_programs.quote, [found["path"], *found["args"]]), '"$@"']
            _programs.write_launcher(
                os.path.join(folder, provider), words, mode=0o755, quoted=True, keep_unchanged=True,
                header="# Qorqbot's own " + provider + ", started so that it does not update itself. "
                       "Written by Qorqbot.\n")
    except OSError:
        return []
    return [folder]
