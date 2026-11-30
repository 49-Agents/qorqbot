"""Every module of the server and of the packages beside it imports on this system.

A server that starts on a system until it reaches one file is not a server that runs there. This test imports every
module of the four packages, so a hidden dependency on one system is found by the run rather than by the person using
it. The modules listed below are the ones the server never imports, with the reason each of them is loaded another way
or belongs to a part Windows does not offer.
"""

from __future__ import annotations

import importlib
import pkgutil
import unittest

# The packages a running server is made of.
PACKAGES = ("qorqut", "qorqut_operations", "qorqut_context", "qorqut_agentic")

# A module the server does not import. Each is loaded another way, or belongs to a part this system does not offer.
NOT_IMPORTED_BY_THE_SERVER = {
    "qorqut.bootstrap.activity_hook":
        "a hook: a client starts it itself, outside the server, so it must not load the layer",
    "qorqut.source_snapshot":
        "loaded by its own path by the installation and export tools, before any package is installed",
    "qorqut_context.claude_tools":
        "the Context tool relay: started as a script of its own beside the client, outside the server",
}

# A module that is a program of its own: the system's launcher starts it, the server imports the package beside it.
PROGRAMS = ("__main__", "qorqut.agentic.__main__", "qorqut.service.__main__", "qorqut.release_worker.__main__",
            "qorqut_context.__main__", "qorqut_agentic.__main__")


def modules():
    """Every module of every package, by its own name."""
    found = []
    for package in PACKAGES:
        loaded = importlib.import_module(package)
        found.append(package)
        for entry in pkgutil.walk_packages(getattr(loaded, "__path__", []), prefix=package + "."):
            found.append(entry.name)
    return sorted(set(found))


class EveryModuleImports(unittest.TestCase):
    def test_every_module_of_the_server_imports(self):
        listed = dict(NOT_IMPORTED_BY_THE_SERVER)
        failures = []
        checked = 0
        for name in modules():
            if name in listed or name.rpartition(".")[2] == "__main__" or name in PROGRAMS:
                continue
            checked += 1
            try:
                importlib.import_module(name)
            except Exception as error:                     # noqa: BLE001 - the failure itself is the finding
                failures.append(f"{name}: {type(error).__name__}: {error}")
        self.assertEqual(failures, [], "these modules did not import:\n" + "\n".join(failures))
        self.assertGreater(checked, 100, "the packages were not read; the test would pass without checking anything")

    def test_every_listed_exception_still_exists(self):
        """A listed name that no longer exists would hide a module nobody checks any more."""
        found = set(modules())
        for name in NOT_IMPORTED_BY_THE_SERVER:
            self.assertIn(name, found, f"{name} is listed as not imported, but there is no such module")


if __name__ == "__main__":
    unittest.main()