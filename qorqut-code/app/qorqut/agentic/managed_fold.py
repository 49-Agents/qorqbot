"""Fold old completed instruction updates into one small retained record.

Every applied managed update keeps its evidence forever: an intent (about 9 MB), a journal and a snapshot of the
binding it replaced (about 2 MB). ``managed_ancestry`` walks the whole chain on every open of the instruction layer
and refuses once the cumulative bytes pass ``MAX_INTENT_BYTES``, so a long-lived installation would eventually be
unable to apply another update.

A fold is the retained answer for the oldest updates: for each folded update it keeps only the few facts the
current-state checks still need (plan digest, the binding digests on either side, the digests of the evidence that
was deleted, the resulting commit, whether it changed files and the feed event it recorded). It is written only right
after a full offline proof of the whole chain by the code that writes it (``fold`` below, called from
``managed_update.apply`` under the exclusive store lock). The bulky evidence is deleted only after the fold file is
durable. The chain walk then stops at the fold's tip binding, and ``managed_journal.discover`` ignores the folded
updates.

What a fold changes: a folded update is no longer re-derived from its intent, which also removes the dependence of old
updates on today's composition assets. What every open still checks for a folded update, because none of it needs the
deleted bytes: its resulting commit is still in the current Git ancestry, its recorded feed event is still the single
identical row in the runtime store, the fold's instance fields equal the installed instance, the newest folded
update is exactly the one the tip binding names, and the base binding is read and validated whole. Directory-identity
checks keep running on the updates that are not folded: at least ``KEEP`` of them always remain, and each new update is
one of them until a later fold.

The file is private to the service user like the rest of the history: whoever can write it can also write the history
and run the installer (the same argument as ``managed_verified``). Unlike that cache it is retained evidence, so a
malformed file is refused, never ignored. A cutover's backup and rollback restore the history directory as a whole,
fold file included.
"""
from __future__ import annotations

import json
import os
import re

from qorqut.private_files import fsync_directory, read_private_file, require_private_directory
from qorqut_agentic.store import Store, _verify_layout
from qorqut_system import private_files
from . import managed_feed, managed_journal
from .installation import MAX_RECORD
from .layout_intent import _conflict
from .support import canonical, digest
from .upgrade import _unique, history_directory, history_snapshot, read_binding_bytes

NAME = 'ancestry-fold.json'
KEEP = 2
_MAX_BYTES = 16 * 1024 * 1024
_MAX_NODES = 10000
_STEPS = 128
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
_HEX40 = re.compile(r'[0-9a-f]{40}\Z')
_INSTANCE_KEYS = ('instance_id', 'root', 'state', 'initial_commit')
_NODE_KEYS = {'plan_digest', 'prior_binding_sha256', 'binding_sha256', 'intent_sha256', 'journal_sha256',
              'resulting_commit', 'changes', 'feed'}
_KEYS = {'schema_version', 'kind', 'instance', 'base_sha256', 'tip_sha256', 'nodes', 'receipt_sha256'}


def location(paths):
    return history_directory(paths) / NAME


def _hex(value, pattern=_HEX64):
    return isinstance(value, str) and pattern.match(value) is not None


def _validate(raw):
    """The parsed fold when ``raw`` is exactly a well-formed, canonical, self-checking fold, else a conflict."""
    try:
        value = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(value, dict) or set(value) != _KEYS or type(value['schema_version']) is not int
                or value['schema_version'] != 1 or value['kind'] != 'agentic_managed_fold_v1'
                or not _hex(value['base_sha256']) or not _hex(value['tip_sha256'])):
            raise ValueError('shape')
        instance = value['instance']
        if (not isinstance(instance, dict) or set(instance) != set(_INSTANCE_KEYS)
                or any(not isinstance(instance[k], str) for k in _INSTANCE_KEYS)):
            raise ValueError('instance')
        nodes = value['nodes']
        if not isinstance(nodes, list) or not 1 <= len(nodes) <= _MAX_NODES:
            raise ValueError('nodes')
        seen = set()
        previous = value['base_sha256']
        for node in nodes:
            if (not isinstance(node, dict) or set(node) != _NODE_KEYS
                    or any(not _hex(node[k]) for k in ('plan_digest', 'prior_binding_sha256', 'binding_sha256',
                                                       'intent_sha256', 'journal_sha256'))
                    or not _hex(node['resulting_commit'], _HEX40) or type(node['changes']) is not bool
                    or node['changes'] is not isinstance(node['feed'], dict)):
                raise ValueError('node')
            if node['plan_digest'] in seen or node['prior_binding_sha256'] != previous:
                raise ValueError('linkage')
            seen.add(node['plan_digest'])
            previous = node['binding_sha256']
        if previous != value['tip_sha256']:
            raise ValueError('tip')
        if (raw != canonical(value) + b'\n'
                or value['receipt_sha256'] != digest({k: v for k, v in value.items() if k != 'receipt_sha256'})):
            raise ValueError('bytes')
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict('Invalid managed ancestry fold') from exc


def load(paths):
    """The validated fold, or None when this installation has none."""
    path = location(paths)
    if not os.path.lexists(path):
        return None
    return _validate(read_private_file(path, max_bytes=_MAX_BYTES))


def folded(paths):
    value = load(paths)
    return frozenset() if value is None else frozenset(node['plan_digest'] for node in value['nodes'])


def check(paths, fold, record, initial, *, offline_read_only):
    """Everything a folded range still has to satisfy when the chain walk reaches its tip binding.

    ``record`` is the tip binding or a view holding at least the keys in ``managed_verified.PRIOR_KEYS``. Returns
    the base binding's exact bytes and parsed record, and the bytes this fold adds to the cumulative bound.
    """
    from . import managed_ancestry
    if fold['instance'] != {k: initial[k] for k in _INSTANCE_KEYS}:
        raise _conflict('Managed ancestry fold belongs to another instance')
    nodes = fold['nodes']
    last = nodes[-1]
    if record.get('managed_upgrade') != {'format_version': 1, 'plan_digest': last['plan_digest'],
                                         'prior_binding_sha256': last['prior_binding_sha256'],
                                         'intent_sha256': last['intent_sha256'],
                                         'resulting_commit': last['resulting_commit']}:
        raise _conflict('Managed ancestry fold does not match its tip binding')
    for node in nodes:
        managed_ancestry._check_ancestor(paths, node['resulting_commit'])
    withfeed = [node for node in nodes if node['changes']]
    if withfeed:
        from .layout_runtime import _offline_reader
        store = Store(paths.agentic_runtime)
        with (_offline_reader(store) if offline_read_only else store.reader()) as conn:
            conn.execute('BEGIN')
            _verify_layout(conn, '3')
            for node in withfeed:
                managed_feed.verify_recorded_event(conn, node['feed'])
    base_raw = read_private_file(history_snapshot(paths, fold['base_sha256']), max_bytes=MAX_RECORD)
    if digest(base_raw) != fold['base_sha256']:
        raise _conflict('Managed ancestry fold base binding changed')
    try:
        base = json.loads(base_raw, object_pairs_hook=_unique)
    except (TypeError, ValueError) as exc:
        raise _conflict('Managed ancestry fold base binding is malformed') from exc
    if not isinstance(base, dict) or 'managed_upgrade' in base:
        raise _conflict('Managed ancestry fold base binding is not a base binding')
    counted = len(base_raw) + os.stat(location(paths), follow_symlinks=False).st_size
    return base_raw, base, counted


def _protected(paths, base, installed, kept):
    """Snapshot digests that must survive: those the walk and the layout proofs still read."""
    from .layout_intent import retained_intents
    keep = set(kept)
    for record in (base, installed):
        metadata = record.get('layout_upgrade')
        if isinstance(metadata, dict) and _hex(metadata.get('prior_binding_sha256')):
            keep.add(metadata['prior_binding_sha256'])
    for intent in retained_intents(paths):
        keep.add(intent['prior_binding_sha256'])
        binding = intent.get('plan', {}).get('binding', {})
        if _hex(binding.get('record_sha256')):
            keep.add(binding['record_sha256'])
    return keep


def _write(paths, raw):
    directory = require_private_directory(history_directory(paths))
    fd, temporary = private_files.make_temporary_file(folder=directory, prefix='.ancestry-fold.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        private_files.set_private(temporary, mode=0o600)
        os.replace(temporary, location(paths))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    fsync_directory(directory)


def _remove(directory, name):
    try:
        size = private_files.stat_entry(directory, name).st_size
    except FileNotFoundError:
        return 0
    private_files.remove_entry(directory, name, missing_ok=True)
    return size


def _cleanup(paths, fold, protected):
    """Delete folded evidence still present; the journal first so a journal never outlives its intent."""
    directory = require_private_directory(history_directory(paths))
    removed = 0
    for node in fold['nodes']:
        pd = node['plan_digest']
        removed += _remove(directory, 'managed-journal-' + pd + '.json')
        removed += _remove(directory, 'managed-intent-' + pd + '.json')
    for sha in {node['prior_binding_sha256'] for node in fold['nodes']} - protected:
        removed += _remove(directory, sha + '.json')
    fsync_directory(directory)
    return removed


def fold(paths, *, keep=KEEP):
    """Prove the whole chain, then fold all but the newest ``keep`` updates. Caller holds the exclusive store lock."""
    from . import installation
    if not os.path.lexists(history_directory(paths)):
        # An installation that has never had an instruction update keeps no history yet: the update creates the folder
        # when it retains the prior binding, after this runs. There is nothing to fold.
        return {'folded': 0}
    directory = require_private_directory(history_directory(paths))
    for name in list(private_files.walk_entries(directory)):
        # Exclusive lock held: a temporary file of an earlier, stopped fold can only be a leftover.
        if name.startswith('.ancestry-fold.') and name.endswith('.tmp'):
            private_files.remove_entry(directory, name, missing_ok=True)
    with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True):
        existing = load(paths)
        installed_raw = read_binding_bytes(paths)
        installed = json.loads(installed_raw, object_pairs_hook=_unique)
        evidence = managed_journal.discover(paths)
        raw, record, unfolded, base_raw = installed_raw, installed, [], None     # unfolded: newest first
        for _ in range(_STEPS):
            if existing is not None and digest(raw) == existing['tip_sha256']:
                break
            metadata = record.get('managed_upgrade')
            if metadata is None:
                base_raw = raw
                break
            pair = evidence.get(metadata['plan_digest'])
            if not pair or set(pair) != {'intent', 'journal'}:
                raise _conflict('Managed completion evidence is missing')
            journal_raw, journal = managed_journal.read_raw(pair['journal'])
            if journal['phase'] != 'complete' or journal['plan_digest'] != metadata['plan_digest']:
                raise _conflict('Managed completion evidence differs')
            unfolded.append({'plan_digest': metadata['plan_digest'],
                             'prior_binding_sha256': metadata['prior_binding_sha256'], 'binding_sha256': digest(raw),
                             'intent_sha256': metadata['intent_sha256'], 'journal_sha256': digest(journal_raw),
                             'resulting_commit': metadata['resulting_commit'], 'changes': journal['git'] is not None,
                             'feed': journal['feed']})
            raw = read_private_file(history_snapshot(paths, metadata['prior_binding_sha256']), max_bytes=MAX_RECORD)
            if digest(raw) != metadata['prior_binding_sha256']:
                raise _conflict('Managed prior binding changed')
            record = json.loads(raw, object_pairs_hook=_unique)
        else:
            raise _conflict('Managed ancestry exceeds its bound')
        if existing is not None:
            if base_raw is not None:
                raise _conflict('Managed ancestry fold is not in the binding ancestry')
            base_sha = existing['base_sha256']
            base_raw = read_private_file(history_snapshot(paths, base_sha), max_bytes=MAX_RECORD)
            if digest(base_raw) != base_sha:
                raise _conflict('Managed ancestry fold base binding changed')
        elif base_raw is None:
            raise _conflict('Managed ancestry has no base binding')
        else:
            base_sha = digest(base_raw)
        base = json.loads(base_raw, object_pairs_hook=_unique)
        oldest_first = unfolded[::-1]
        count = len(oldest_first)
        if count <= keep:
            if existing is None:
                return {'folded': 0}
            protected = _protected(paths, base, installed, {existing['base_sha256'], existing['tip_sha256'],
                                                            digest(installed_raw),
                                                            *(n['prior_binding_sha256'] for n in oldest_first)})
            return {'folded': 0, 'nodes': len(existing['nodes']), 'removed_bytes': _cleanup(paths, existing, protected)}
        to_fold = oldest_first[:count - keep]
        if base_sha != (to_fold[0]['prior_binding_sha256'] if existing is None else existing['base_sha256']):
            raise _conflict('Managed ancestry base binding differs')
        nodes = (existing['nodes'] if existing is not None else []) + to_fold
        tip = to_fold[-1]['binding_sha256']
        body = {'schema_version': 1, 'kind': 'agentic_managed_fold_v1',
                'instance': {k: installed[k] for k in _INSTANCE_KEYS}, 'base_sha256': base_sha, 'tip_sha256': tip,
                'nodes': nodes}
        value = {**body, 'receipt_sha256': digest(body)}
        data = canonical(value) + b'\n'
        if len(data) > _MAX_BYTES:
            raise _conflict('Managed ancestry fold exceeds its size bound')
        _validate(data)
        _write(paths, data)
        if load(paths) != value:
            raise _conflict('Invalid managed ancestry fold')
        kept = oldest_first[len(to_fold):]
        protected = _protected(paths, base, installed, {base_sha, tip, digest(installed_raw),
                                                        *(n['prior_binding_sha256'] for n in kept)})
        return {'folded': len(to_fold), 'nodes': len(nodes), 'removed_bytes': _cleanup(paths, value, protected)}
