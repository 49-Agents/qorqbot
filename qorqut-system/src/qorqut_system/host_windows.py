"""The mount table and the interface addresses on Windows: both refused.

The only caller of both is the release worker's session backup, which selects fixed Unix mounts on the release machines
and is not part of a server on Windows. Windows keeps its volumes and its addresses in forms of its own, so this says
what is missing instead of returning a guess.
"""

from __future__ import annotations

from .errors import UnsupportedSystem


def mounts():
    raise UnsupportedSystem("The mount table is read only for the release worker's session backup, which runs on the release machines; Windows has no table of that form")


def local_addresses():
    raise UnsupportedSystem("The addresses of this machine are read only for the release worker's session backup, which runs on the release machines; Windows lists them in a form this layer does not read")