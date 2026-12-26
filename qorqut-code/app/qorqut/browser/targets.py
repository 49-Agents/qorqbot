import sys, types
from pathlib import Path

from qorqut import native_paths
from qorqut.service import browser_surfaces
from qorqut_operations.contracts import DomainError
from qorqut_system import platform

DESKTOP_DIRECTORY = Path("/etc/qorqut-browser-desktops")
DESKTOP_TARGETS = {"ordubashy-browser": "ordubashy", "outlook-browser": "outlook"}  # surface ID -> desktop configuration
DESKTOP_KEY = "desktop:"


class BrowserTargets:
    def __init__(self, runtime, *, desktops=DESKTOP_DIRECTORY):
        if (native_paths.root() is not None or native_paths.folder_root() is not None) and desktops == DESKTOP_DIRECTORY:
            desktops = runtime.paths.instance_root / "config/browser-desktops"
        self.runtime, self.desktops, self.helper = runtime, Path(desktops), None

    def registry(self):
        return browser_surfaces.read(self.runtime.paths)

    def surface(self, surface_id):
        registry = self.registry()
        surface = registry and registry["surfaces"].get(surface_id)
        return surface if surface and surface["kind"] == "browser" else None

    def resolve(self, surface_id, project_id):
        surface = self.surface(surface_id) if project_id is None else None
        if surface is None:
            raise DomainError("not_found", "The browser is unavailable")
        found = {"id": surface_id, "label": surface["label"], "project_id": None, "viewer_url": surface["viewer_url"]}
        if "width" in surface:
            found.update(width=surface["width"], height=surface["height"])
        return found

    def catalog(self):
        if platform.family() != 'linux':
            return []
        surface = self.surface("ordubashy-browser")  # the Outlook desktop is the email engine's
        return [{"id": "ordubashy-browser", "label": surface["label"]}] if surface else []

    def own_surfaces(self, registry, principal_id):
        binding = registry["agents"].get(principal_id) if registry else None
        return set(binding["browsers"]) if binding else set()

    def desktop_target(self, browser_key, runtime_dir):
        name = DESKTOP_TARGETS.get(browser_key.removeprefix(DESKTOP_KEY))
        if name is None or not browser_key.startswith(DESKTOP_KEY):
            raise DomainError("forbidden", "The browser target is not a configured managed desktop")
        helper = self.session_helper()
        try:
            session = helper.load(str(self.desktops / f"{name}.json"))
        except helper.ConfigError:
            raise DomainError("operation_unavailable", "The selected browser desktop is not configured") from None
        if session.name != name:
            raise DomainError("operation_unavailable", "The selected browser desktop configuration names another session")
        return {"cdp_endpoint": f"http://127.0.0.1:{session.cdp_port}", "generation": "configured", "instance": browser_key,
                "runtime_dir": runtime_dir, "browser_key": browser_key}

    def session_helper(self):
        if platform.family() != 'linux':
            raise DomainError("operation_unavailable", "Managed X11 browser desktops are supported only on Linux; "
                              "use the agent's headless browser on this platform")
        if self.helper is None:
            from qorqut.installation import component
            path = component(self.runtime.paths, "app") / "tools/browser/desktop_session.py"
            try:
                source = path.read_text(encoding="utf-8")
            except OSError:
                raise DomainError("operation_unavailable", "The browser desktop helper is unavailable") from None
            # In memory, so that nothing is written beside an immutable source; its dataclasses need sys.modules.
            name = "qorqut_desktop_session"
            module = sys.modules[name] = types.ModuleType(name)
            module.__file__ = str(path)
            try:
                exec(compile(source, str(path), "exec"), module.__dict__)
            except BaseException:
                sys.modules.pop(name, None)
                raise
            self.helper = module
        return self.helper
