import os, subprocess, sys
from pathlib import Path

from qorqut import native_paths
from qorqut_system import processes as _processes

from . import agent_browsers
from .agent_supervisor import FOLDERS


class NativeLauncher:
    def __init__(self, state_root):
        self.root = Path(state_root)

    def directory(self, unit):
        if not agent_browsers.UNIT.fullmatch(unit):
            raise ValueError('Invalid browser supervisor identity')
        if self.root.is_dir():
            for path in self.root.iterdir():
                if path.is_dir() and agent_browsers.unit_name(self.root, path.name) == unit:
                    return path
        return None

    def state(self, unit):
        directory = self.directory(unit)
        meta = directory and agent_browsers._read_json(directory / 'meta.json')
        held = meta is not None and agent_browsers.supervisor_state(directory, meta).get('held')
        return 'active' if held else 'inactive'

    def active(self, unit):
        return self.state(unit) == 'active'

    def start(self, unit, directory):
        directory = Path(directory)
        if directory.parent != self.root or agent_browsers.unit_name(self.root, directory.name) != unit:
            raise ValueError('Browser supervisor does not belong to this installation')
        if self.active(unit):
            return False
        search_path = os.environ.get('PATH', os.defpath) if native_paths.folder_root() else os.defpath
        env = native_paths.environment({'PATH': search_path, 'HOME': str(directory), 'LANG': 'C.UTF-8',
                                        'PYTHONDONTWRITEBYTECODE': '1'})
        env.update(agent_browsers.supervisor_environment())
        for key, name in FOLDERS:
            path = directory / name
            path.mkdir(mode=0o700, exist_ok=True)
            env[key] = str(path)
        with (directory / 'supervisor.log').open('ab') as log:
            _processes.start_in_background([sys.executable, '-B', '-m', 'qorqut.browser.agent_supervisor', '--state',
                                            str(directory)], env=env, cwd=directory, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log, close_fds=True)
        return True

    def stop(self, unit):
        self.directory(unit)  # only checked: the manager has already stopped the exact recorded processes
