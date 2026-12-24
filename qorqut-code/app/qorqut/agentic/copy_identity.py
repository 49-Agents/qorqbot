"""Explicit installer or restore receipt for a copy retaining its canonical instance paths.

Only completed, verified source histories can be authorized. This receipt binds
their exact intent hashes to the copied directories; it neither changes retained
evidence nor relaxes identity checks for an unfinished update. All content, Git,
runtime and ancestry checks still run normally when the copy is opened.
"""
from pathlib import Path
import json
import os
import stat

from qorqut import file_identity
from qorqut.private_files import fsync_directory, read_private_file, write_private_file
from qorqut_system import private_files
from .support import canonical

RECEIPT = 'agentic-copy-identity.json'


def identities(root, state):
    result = {}
    for name, path in (('root', root), ('state', state), ('git', root / '.git')):
        if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError('Copied Agentic directories must be absolute and not symlinks')
        info = private_files.stat_folder(path)
        if not stat.S_ISDIR(info.st_mode) or not private_files.is_mine(info):
            raise ValueError('Copied Agentic directories must be owned by the installer')
        result[name] = {'device': info.st_dev, 'inode': info.st_ino,
                        'mode': private_files.mode_of(info, mask=0o7777)}
    return result


def _names_the_present_folders(saved, paths):
    """Whether saved identities are those of the folders there now, by the rule a start uses (``file_identity``)."""
    present = identities(paths.agentic_root, paths.agentic_runtime)
    places = {'root': paths.agentic_root, 'state': paths.agentic_runtime, 'git': paths.agentic_root / '.git'}
    return (isinstance(saved, dict) and set(saved) == set(present)
            and all(file_identity.matches(saved[name], present[name], file_identity.parent_volume(places[name]))
                    for name in present))


def _without_devices(value):
    if not isinstance(value, dict):
        return value
    return {key: _without_devices(item) for key, item in value.items() if key != 'device'}


def authorize_copy(source_paths, destination_root):
    """Verify the source read-only and exclusively create the destination receipt.

    The service must subsequently see the copy at the source's canonical paths
    (for example through an isolated mount namespace). Ordinary path relocation
    and copying an interrupted update are deliberately unsupported.
    """
    from .installation import _validated_installed_binding, MAX_RECORD, RECORD
    from . import managed_journal

    destination = Path(destination_root)
    root = destination / source_paths.agentic_root.relative_to(source_paths.instance_root)
    state = destination / source_paths.agentic_runtime.relative_to(source_paths.instance_root)
    source_identity = identities(source_paths.agentic_root, source_paths.agentic_runtime)
    target_identity = identities(root, state)
    if source_identity == target_identity:
        raise ValueError('Destination must be a separate copy')
    # Normal readers use SQLite's read-only WAL transactions, so the original
    # service can remain online while its completed history is verified.
    with _validated_installed_binding(source_paths, timeout=30) as record:
        before = read_private_file(source_paths.instance_root / 'config' / RECORD, max_bytes=MAX_RECORD)
        if read_private_file(destination / 'config' / RECORD, max_bytes=MAX_RECORD) != before:
            raise ValueError('Copied binding differs from the verified source')
        nodes = {}
        for plan, pair in managed_journal.discover(source_paths).items():
            journal = managed_journal.read(pair['journal'])
            if journal['phase'] != 'complete':
                raise ValueError('An unfinished update cannot be copied')
            nodes[plan] = journal['intent_sha256']
        if identities(source_paths.agentic_root, source_paths.agentic_runtime) != source_identity:
            raise ValueError('Source directories changed during verification')
        receipt = {'version': 1, 'instance_id': record['instance_id'],
                   'canonical_root': str(source_paths.instance_root),
                   'source': source_identity, 'destination': target_identity, 'nodes': nodes}
        write_private_file(destination / 'config', RECEIPT, canonical(receipt) + b'\n')
    return {'authorized_completed_updates': len(nodes), 'instance_id': record['instance_id']}


def authorize_restored(paths):
    """Write the receipt of a restored installation whose original folders are gone.

    Only a restore calls this, once, holding the lifetime lock, when the Agentic folder, its state and the binding are
    in place at the original path. The source folders are the ones the retained updates name. Nothing here can tell
    whether those folders still exist somewhere else; the caller has to know that they are gone.
    """
    from .installation import _validated_installed_binding, MAX_RECORD, RECORD
    from . import managed_intent, managed_journal
    from .layout_intent import MAX_INTENT_BYTES
    from .upgrade import history_snapshot
    from qorqut_agentic.store import Store

    config = paths.instance_root / 'config'
    record = json.loads(read_private_file(config / RECORD, max_bytes=MAX_RECORD))
    if record['root'] != str(paths.agentic_root) or record['state'] != str(paths.agentic_runtime):
        raise ValueError('The binding belongs to another installation path')
    with Store(paths.agentic_runtime).reader() as conn:
        if dict(conn.execute('SELECT key,value FROM meta')).get('instance_id') != record['instance_id']:
            raise ValueError('The binding belongs to another instance')

    nodes, sources = {}, {}
    for plan, pair in managed_journal.discover(paths).items():
        journal = managed_journal.read(pair['journal']) if 'journal' in pair else None
        if journal is None or journal['phase'] != 'complete':
            raise ValueError('An unfinished update must be finished before the copy receipt can be written')
        try:
            prior = read_private_file(history_snapshot(paths, journal['prior_binding_sha256']), max_bytes=MAX_RECORD)
            intent = managed_intent._read_retained(
                paths, read_private_file(pair['intent'], max_bytes=MAX_INTENT_BYTES), prior)
            identity = intent['plan']['identity']
            agrees = (intent['plan']['plan_digest'] == plan and journal['intent_sha256'] == intent['receipt_sha256']
                      and file_identity.records_match(identity['root'],
                                                      {k: journal['root'][k] for k in ('device', 'inode')}))
        except Exception as exc:
            raise ValueError('A retained update journal does not agree with its intent') from exc
        if not agrees:
            raise ValueError('A retained update journal does not agree with its intent')
        nodes[plan] = journal['intent_sha256']
        sources[plan] = {'root': journal['root'], 'state': identity['state'], 'git': journal['gitdir']}

    path, pending = config / RECEIPT, '.' + RECEIPT + '.pending'
    private_files.remove_entry(config, pending, missing_ok=True)  # left by a stopped call
    result = {'authorized_completed_updates': 0, 'instance_id': record['instance_id']}

    def open_as_a_start_does():
        with _validated_installed_binding(paths, timeout=30):
            pass

    if not os.path.lexists(path):
        try:
            open_as_a_start_does()
            return result  # no managed update, or the updates name the folders that are there
        except Exception as exc:
            if not nodes:
                raise ValueError('The installation does not open: ' + str(exc)) from exc

    receipt = None
    if nodes:
        receipt = {'version': 1, 'instance_id': record['instance_id'], 'canonical_root': str(paths.instance_root),
                   'destination': identities(paths.agentic_root, paths.agentic_runtime)}
        first = next(iter(sources.values()))
        if all(source == first for source in sources.values()):
            receipt.update(source=first, nodes=nodes)
        else:  # updates from before and after an earlier restore; earlier code refuses this format
            receipt.update(version=2, nodes={plan: {'intent_sha256': nodes[plan], 'source': sources[plan]}
                                             for plan in nodes})

    written = False
    if os.path.lexists(path):
        # A restart renumbers devices, so those numbers alone do not make it another receipt.
        try:
            same = (receipt is not None and canonical(_without_devices(json.loads(
                read_private_file(path, max_bytes=65536)))) == canonical(_without_devices(receipt)))
        except ValueError:
            same = False
        if not same:
            raise ValueError('A copy receipt that this restore did not write is already there')
    else:
        # The final name only ever holds the complete receipt, and nothing is replaced.
        write_private_file(config, pending, canonical(receipt) + b'\n')
        private_files.link_entry(config, pending, RECEIPT)
        private_files.remove_entry(config, pending)
        fsync_directory(config)
        written = True
    try:
        open_as_a_start_does()
    except Exception as exc:
        if written:
            private_files.remove_entry(config, RECEIPT)
            fsync_directory(config)
        raise ValueError('The installation does not open with its copy receipt: ' + str(exc)) from exc
    result['authorized_completed_updates'] = len(nodes)
    return result


def accepts(paths, record, intent, journal):
    """An explicit receipt authorizes only its exact completed source identities."""
    path = paths.instance_root / 'config' / RECEIPT
    if not os.path.lexists(path):
        return False
    receipt = json.loads(read_private_file(path, max_bytes=65536))
    # Version 1 names one source for all updates, version 2 one source for each update.
    version = receipt.get('version')
    keys = {'version', 'instance_id', 'canonical_root', 'destination', 'nodes'}
    if (version not in (1, 2) or set(receipt) != (keys | {'source'} if version == 1 else keys)
            or receipt['instance_id'] != record['instance_id']
            or receipt['canonical_root'] != str(paths.instance_root)
            or journal['phase'] != 'complete'
            or not _names_the_present_folders(receipt['destination'], paths)):
        return False
    node = receipt['nodes'].get(intent['plan']['plan_digest'])
    if version == 1:
        source = receipt['source']
    elif isinstance(node, dict) and set(node) == {'intent_sha256', 'source'}:
        node, source = node['intent_sha256'], node['source']
    else:
        return False
    return (node == intent['receipt_sha256'] and set(source) == {'root', 'state', 'git'}
            and file_identity.records_match(journal['root'], source['root'])
            and file_identity.records_match(journal['gitdir'], source['git'])
            and all(file_identity.records_match(intent['plan']['identity'][name],
                                                {k: source[name][k] for k in ('device', 'inode')})
                    for name in ('root', 'state')))
