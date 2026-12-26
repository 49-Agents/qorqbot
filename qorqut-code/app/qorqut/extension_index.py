from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import platform as _platform
from typing import Any

from qorqut.bootstrap.extension_bundle import BUNDLE_PLATFORM, SHA256, unique_object
from qorqut.extension_contract import PLATFORMS, SETUP_KINDS, SPECIFIER, VERSION, _matches, _text
from qorqut.extensions import EXTENSION_ID

FORMAT = 1
ANY = "any"
INDEX_FILE = "extensions-index.json"
CONFIG_KEY = "extensions_index"
NOT_INSTALLED, UNSUPPORTED = "not_installed", "unsupported"
LOGGER = logging.getLogger(__name__)


class ExtensionIndexError(ValueError):
    """The message is the reason, in one sentence."""


@dataclass(frozen=True)
class Bundle:
    platform: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class Entry:
    id: str
    version: str
    name: str
    summary: str
    requires_qorqbot: str
    platforms: tuple[str, ...]
    setup_kind: str
    requires_extensions: tuple[str, ...]
    folder_sha256: str
    bundles: tuple[Bundle, ...]


@dataclass(frozen=True)
class Index:
    app_version: str
    entries: tuple[Entry, ...]

    def entry(self, extension_id: str) -> Entry | None:
        return next((item for item in self.entries if item.id == extension_id), None)

    def entry_for(self, extension_id: str, platform: str) -> tuple[Entry, Bundle] | None:
        """With the bundle made for `platform`, else the one for any; None without either."""
        if (entry := self.entry(extension_id)) is None:
            return None
        made = {item.platform: item for item in entry.bundles}
        bundle = made.get(platform) or made.get(ANY)
        return (entry, bundle) if bundle else None


def _require(condition, message):
    if not condition:
        raise ExtensionIndexError(message)


def _keys(value: Any, keys, where: str) -> dict:
    _require(isinstance(value, dict), f"{where} must be a JSON object.")
    if set(value) != set(keys):
        missing = sorted(set(keys) - set(value))
        detail = (f"lacks {missing[0]!r}" if missing
                  else f"has the unknown field {sorted(set(value) - set(keys))[0]!r}")
        raise ExtensionIndexError(f"{where} {detail}.")
    return value


def _strings(value: dict, where: str, *keys):
    for key in keys:
        _require(_text(value[key]), f"{where} {key} must be a non-empty string.")


def _digest(value: dict, key: str, where: str):
    _require(_matches(SHA256, value[key]), f"{where} has a {key} that is not 64 lowercase hexadecimal characters.")


def _bundle(value: Any, where: str) -> Bundle:
    value = _keys(value, Bundle.__dataclass_fields__, where)
    _digest(value, "sha256", where)
    _require(type(value["size"]) is int and value["size"] >= 0,
             f"{where} has a size that is not a whole number of bytes.")
    _require(_matches(BUNDLE_PLATFORM, value["platform"]),
             f"{where} has a platform that is not any or a platform and processor such as linux-x86_64.")
    _strings(value, where, "url")
    return Bundle(**value)


def _entry(value: Any, number: int) -> Entry:
    where = f"The index entry {number}"
    value = _keys(value, Entry.__dataclass_fields__, where)
    _require(_matches(EXTENSION_ID, value["id"]), f"{where} has an id that is not an extension id.")
    where = f"The index entry {value['id']!r}"
    _require(_matches(VERSION, value["version"]),
             f"{where} has a version that is not three numbers separated by dots.")
    spec = value["requires_qorqbot"]
    _require(isinstance(spec, str) and SPECIFIER.fullmatch(spec.replace(" ", "")),
             f"{where} has a requires_qorqbot that is not comparisons against a version.")
    platforms, needed = value["platforms"], value["requires_extensions"]
    _require(isinstance(platforms, list) and platforms and all(item in PLATFORMS for item in platforms)
             and len(set(platforms)) == len(platforms),
             f"{where} must have platforms as a list of {', '.join(PLATFORMS)}, each at most once.")
    _require(value["setup_kind"] in SETUP_KINDS, f"{where} has an unknown setup_kind.")
    _require(isinstance(needed, list) and all(_matches(EXTENSION_ID, item) for item in needed),
             f"{where} must have requires_extensions as a list of extension ids.")
    _require(value["id"] not in needed, f"{where} names itself in requires_extensions.")
    _require(len(set(needed)) == len(needed), f"{where} repeats an id in requires_extensions.")
    _digest(value, "folder_sha256", where)
    _require(isinstance(value["bundles"], list) and value["bundles"],
             f"{where} must have bundles as a non-empty list.")
    bundles = tuple(_bundle(item, f"{where}, bundle {count}") for count, item in enumerate(value["bundles"], 1))
    _require(len({item.platform for item in bundles}) == len(bundles), f"{where} has two bundles for one platform.")
    _strings(value, where, "name", "summary")
    return Entry(**{**value, "platforms": tuple(platforms), "requires_extensions": tuple(needed), "bundles": bundles})


def parse(value: Any) -> Index:
    value = _keys(value, ("format", "app_version", "extensions"), "The extension index")
    _require(type(value["format"]) is int and value["format"] == FORMAT,
             f"The extension index must have format {FORMAT}.")
    _require(_matches(VERSION, value["app_version"]),
             "The extension index has an app_version that is not three numbers separated by dots.")
    _require(isinstance(value["extensions"], list), "The extension index must have extensions as a list.")
    entries = tuple(_entry(item, number) for number, item in enumerate(value["extensions"], 1))
    ids = [item.id for item in entries]
    if repeated := sorted(name for name in ids if ids.count(name) > 1):
        raise ExtensionIndexError(f"The extension index lists {repeated[0]!r} twice.")
    return Index(value["app_version"], entries)


def load(path: Path) -> Index:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ExtensionIndexError(f"The extension index cannot be read: {exc.__class__.__name__}.") from None
    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError as exc:
        raise ExtensionIndexError(f"The extension index is not valid JSON: {exc}.") from None
    return parse(value)


def bundle_platform(platform: str, machine: str | None = None) -> str:
    """`platform` is the manifest's name (`linux`, `mac`); gives e.g. `mac-arm64`."""
    machine = (machine or _platform.machine()).lower()
    return f"{platform}-{ {'amd64': 'x86_64', 'aarch64': 'arm64'}.get(machine, machine)}"


def index_path(paths) -> Path:
    from qorqut.installation import installation_config
    configured = (installation_config() or {}).get(CONFIG_KEY)
    return Path(configured) if configured else paths.component("app").parent / INDEX_FILE


def app_index(paths) -> Index | None:
    """None for a missing or malformed index; the latter is logged."""
    path = index_path(paths)
    if path.exists():
        try:
            return load(path)
        except ExtensionIndexError as exc:
            LOGGER.warning("extension_index_refused path=%s reason=%s", path.name, exc)
    return None


def offered(index, found, *, app_version, platform, machine=None):
    """The entries with no installed folder, as the registry lists them."""
    from qorqut.extension_registry import InstalledExtension, unfit

    if index is None:
        return ()
    present = {item.id for item in found}
    fine = {item.id for item in found if item.fine}
    needs = bundle_platform(platform, machine)
    absent = [entry for entry in index.entries if entry.id not in present]
    reasons = {entry.id: unfit(entry, app_version, platform)
               or (None if index.entry_for(entry.id, needs) else f"No bundle of it is made for {needs}.")
               for entry in absent}
    blocked = True
    while blocked:
        # Taken once per pass: it decides which missing extension a reason names.
        usable = fine | {key for key, reason in reasons.items() if reason is None}
        blocked = {entry.id: f"It needs the extension {missing!r}, which cannot be installed here."
                   for entry in absent if reasons[entry.id] is None
                   if (missing := next((other for other in entry.requires_extensions if other not in usable), None))}
        reasons.update(blocked)
    return tuple(InstalledExtension(entry.id, None, "downloadable", None, entry.version,
                                    UNSUPPORTED if reasons[entry.id] else NOT_INSTALLED, reasons[entry.id],
                                    (), (), None, entry.name, entry.summary) for entry in absent)
