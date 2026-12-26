"""The locks hold every third-party package the first-party packages declare, on every platform, with checksums."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("python_lock", ROOT / "qorqut-code/tools/python_lock.py")
python_lock = importlib.util.module_from_spec(spec)
spec.loader.exec_module(python_lock)
PLATFORMS = {("linux", "x86_64"), ("darwin", "arm64"), ("darwin", "x86_64"), ("win32", "AMD64")}


class Locks(unittest.TestCase):
    def test_each_declared_requirement_is_locked_to_a_version_it_allows(self):
        runtime, build = python_lock.declared(ROOT)
        for name, wanted in ((python_lock.RUNTIME_LOCK, runtime), (python_lock.TOOLS_LOCK, [*build, *python_lock.TOOLS])):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn(python_lock.OPTIONS, text)
            for system, machine in PLATFORMS:
                locked = {python_lock.canonicalize_name(item.name): (str(item.specifier), hashes)
                          for item, hashes in python_lock.entries(python_lock.for_platform(text, system, machine))}
                for row in map(python_lock.Requirement, wanted):
                    if row.marker is None or row.marker.evaluate({"sys_platform": system, "extra": ""}):
                        with self.subTest(lock=name, system=system, requirement=str(row)):
                            version, _ = locked[python_lock.canonicalize_name(row.name)]
                            self.assertTrue(row.specifier.contains(version.removeprefix("==")), "run tools/python_lock.py")
                for package, (version, hashes) in locked.items():
                    self.assertTrue(version.startswith("==") and hashes and all(h.startswith("sha256:") for h in hashes), package)

    def test_a_platform_gets_only_its_own_packages(self):
        text = (ROOT / python_lock.RUNTIME_LOCK).read_text(encoding="utf-8")
        names = lambda system: {item.name for item, _ in python_lock.entries(python_lock.for_platform(text, system, "x86_64"))}
        self.assertIn("psutil", names("darwin"))
        self.assertNotIn("psutil", names("linux"))
        self.assertEqual(names("win32") - names("linux"), {"pywin32"})


if __name__ == "__main__":
    unittest.main()
