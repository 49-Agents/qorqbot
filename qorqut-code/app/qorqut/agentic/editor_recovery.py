"""Durable recovery evidence for dashboard file commits."""
import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

JOURNAL = 'editor-commit.json'
LOG = logging.getLogger(__name__)


def _write(path, data):
    fd, name = tempfile.mkstemp(prefix='.editor-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        private_files.fsync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def original_matches(layer, path, before, mode):
    tree = layer.catalog.ctx.tree
    kind = tree.kind(path)
    if before is None:
        return kind == 'missing'
    return kind == 'file' and tree.mode(path) == mode and tree.digest(path).sha256 == digest(before)


def begin(layer, path, action, before, after, mode, prior_head):
    if not original_matches(layer, path, before, mode):
        raise DomainError('revision_conflict', 'This file changed before the edit could be applied',
                          details={'path': path})
    state = Path(layer.catalog.ctx.store.state_dir)
    journal = state / JOURNAL
    if journal.exists():
        raise RuntimeError('editor recovery journal already exists')
    folder = Path(private_files.make_temporary_folder(state, prefix='editor-commit-'))
    try:
        if before is not None:
            _write(folder / 'before', before)
        private_files.fsync_directory(state)
        record = {'path': path, 'action': action, 'before': digest(before), 'after': digest(after),
                  'mode': mode, 'prior_head': prior_head, 'change_id': None, 'folder': folder.name}
        _write(journal, json.dumps(record, sort_keys=True).encode('utf-8'))
        return record
    except BaseException:
        shutil.rmtree(folder)
        raise


def update(layer, record):
    path = Path(layer.catalog.ctx.store.state_dir) / JOURNAL
    _write(path, json.dumps(record, sort_keys=True).encode('utf-8'))


def clear(layer, record):
    state = Path(layer.catalog.ctx.store.state_dir)
    (state / JOURNAL).unlink(missing_ok=True)
    private_files.fsync_directory(state)
    shutil.rmtree(state / record['folder'], ignore_errors=True)
    private_files.fsync_directory(state)


def _index(layer, path):
    git = layer.history.git
    raw = git.run(['ls-files', '--stage', '-z', '--', path]).stdout
    if not raw:
        return None
    rows = raw.split(b'\0')
    if len(rows) != 2 or rows[1] or b'\t' not in rows[0]:
        return False
    metadata, name = rows[0].split(b'\t', 1)
    fields = metadata.split()
    if len(fields) != 3 or fields[2] != b'0' or os.fsdecode(name) != path:
        return False
    blob = git.run(['cat-file', 'blob', fields[1].decode('ascii')]).stdout
    return (fields[0].decode('ascii'), digest(blob))


def _tree_entry(layer, head, path):
    if head is None:
        return None
    git = layer.history.git
    raw = git.run(['ls-tree', '-z', head, '--', path]).stdout
    if not raw:
        return None
    metadata, _ = raw.rstrip(b'\0').split(b'\t', 1)
    mode, kind, oid = metadata.split()
    if kind != b'blob':
        return False
    return (mode.decode('ascii'), digest(git.run(['cat-file', 'blob', oid.decode('ascii')]).stdout))


def _after_index(record):
    if record['after'] is None:
        return None
    mode = record['mode'] if record['mode'] is not None else 0o644
    return ('100755' if mode & 0o111 else '100644', record['after'])


def classify(layer, record):
    """Classify only states that are safe to finish or undo."""
    path = record['path']
    tree = layer.catalog.ctx.tree
    kind = tree.kind(path)
    if kind not in ('file', 'missing'):
        return 'conflict'
    current = tree.digest(path).sha256 if kind == 'file' else None
    history = layer.history
    head = history._head()
    index = _index(layer, path)
    head_entry = _tree_entry(layer, head, path)
    mode = tree.mode(path) if kind == 'file' else None
    current_entry = None if kind == 'missing' else ('100755' if mode & 0o111 else '100644', current)
    expected_mode = record['mode'] if record['mode'] is not None else 0o644
    after_matches = current == record['after'] and (kind == 'missing' or mode == expected_mode)
    before_matches = current == record['before'] and (kind == 'missing' or mode == record['mode'])
    if head != record['prior_head'] and head is not None and after_matches:
        parents = history.git.run(['rev-list', '--parents', '-n', '1', head]).stdout.decode().split()
        expected_parents = [head] + ([record['prior_head']] if record['prior_head'] else [])
        files = history._commit_files(head)
        subject = history.git.run(['log', '-1', '--format=%s', head]).stdout.decode().rstrip('\n')
        if (index == head_entry == _after_index(record) and parents == expected_parents and
                len(files) == 1 and files[0]['path'] == path and record['change_id'] and
                subject == 'Owner ' + record['action'] + ': ' + path):
            return 'link'
    held = (head_entry[1] if head_entry else None) == record['before']  # Git still has the original.
    if index == head_entry == current_entry and (held or head != record['prior_head']):
        return 'obsolete'  # Clean for Git, whoever restored it and with whatever permissions.
    if head == record['prior_head'] and (after_matches or before_matches) and index in (head_entry, _after_index(record)):
        return 'rollback'
    return 'conflict'


def _recover(layer):
    """Recover one interrupted editor commit, or return its conflicting path."""
    import base64

    state = Path(layer.catalog.ctx.store.state_dir)
    journal = state / JOURNAL
    if not journal.exists():
        return None
    record = json.loads(journal.read_text('utf-8'))
    path = record['path']
    outcome = classify(layer, record)
    if outcome == 'conflict':
        return path
    if outcome == 'obsolete':
        if layer.history._head() != record['prior_head']:
            LOG.info('Editor recovery cleared obsolete journal for %s after HEAD changed', path)
        clear(layer, record)
        return None
    if outcome == 'link':
        change = layer.changes.get(record['change_id'])['change']
        if not any(item['path'] == path and item['after_sha256'] == record['after']
                   for item in change['files']):
            return path
        commit = layer.history._head()
        try:
            layer.changes.link_commit(commit, {path: record['after']})
        except Exception:
            LOG.error('Editor change linkage failed for %s at %s', path, commit)
    else:
        before = None
        if record['before'] is not None:
            folder = record['folder']
            if not folder.startswith('editor-commit-') or '/' in folder:
                return path
            before = (state / folder / 'before').read_bytes()
            if digest(before) != record['before']:
                return path
        attr = {'actor_id': 'owner', 'actor_kind': 'human',
                'reason': 'Recover interrupted dashboard edit', 'source_refs': []}
        if not original_matches(layer, path, before, record['mode']):
            if before is None:
                undo = {'op': 'delete', 'path': path, 'expected_sha256': record['after']}
            else:
                undo = {'op': 'create' if record['after'] is None else 'edit', 'path': path,
                        'content_base64': base64.b64encode(before).decode('ascii')}
                if record['after'] is not None:
                    undo['expected_sha256'] = record['after']
            layer.authoring._restore(attr, undo, record['mode'])
        if _index(layer, path) != _tree_entry(layer, record['prior_head'], path):
            if record['prior_head'] is None:
                layer.history.git.run(['rm', '--cached', '--ignore-unmatch', '-r', '--', path])
            else:
                layer.history.git.run(['reset', '-q', 'HEAD', '--', path])
    clear(layer, record)
    return None


def recover(layer):
    if not (Path(layer.catalog.ctx.store.state_dir) / JOURNAL).exists():
        return None  # The usual case, answered without the layer lock.
    with layer.catalog.ctx.store.lock(exclusive=True):
        return _recover(layer)
