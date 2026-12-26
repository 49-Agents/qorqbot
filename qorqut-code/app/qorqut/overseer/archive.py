import json
import os
from pathlib import Path
import re
import stat

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files

from .common import is_namespace, refuse
from .provenance import canonical, content_hash


def _encoded(value):
    try:
        return canonical(value).encode()
    except (TypeError, ValueError) as exc:
        raise DomainError('validation_error', 'Material must be JSON serializable') from exc


def _check_run(run_ref):
    refuse(not isinstance(run_ref, dict)
           or set(run_ref) != {'provider', 'agent_id', 'conversation_id', 'run_id', 'namespace'},
           'validation_error', 'A registered Overseer conversation reference is required')
    named = [run_ref['agent_id'], run_ref['conversation_id']]
    if run_ref['run_id'] is not None:
        named.append(run_ref['run_id'])
    namespace = run_ref['namespace']
    refuse(run_ref['provider'] != 'qorqut_overseer' or not all(isinstance(name, str) and name for name in named)
           or not isinstance(namespace, dict) or set(namespace) != {'kind', 'project_id'} or not is_namespace(namespace),
           'validation_error', 'Invalid Overseer conversation reference')


class PrivateArchive:
    """authorize(ref) and authorize_retention(run_ref, action=...) raise to refuse; both run on every use."""

    def __init__(self, root, authorize, authorize_retention=None):
        self.root = Path(root)
        refuse(not self.root.is_absolute() or '..' in self.root.parts or os.path.realpath(self.root) != str(self.root),
               'invalid_configuration', 'Archive root must be an explicit absolute non-symlink path')
        if not callable(authorize):
            raise TypeError('Current access validation is required')
        try:
            info = private_files.stat_folder(self.root)
        except OSError as exc:
            raise DomainError('invalid_configuration', 'Private archive root is unavailable') from exc
        refuse(not stat.S_ISDIR(info.st_mode) or not private_files.is_private_and_mine(info),
               'invalid_configuration', 'Private archive root must be owner-private')
        self.authorize, self.authorize_retention = authorize, authorize_retention

    def _admit(self, material, action):
        """A manifest without source_refs fails only after its run_ref was authorized."""
        run_ref = material['run_ref']
        if action is None:
            self.authorize(run_ref)
        else:
            _check_run(run_ref)
            refuse(not callable(self.authorize_retention), 'forbidden', 'Current Overseer retention authority is required')
            self.authorize_retention(run_ref, action=action)
        for ref in material['source_refs']:
            self.authorize(ref)

    def capture(self, source_ref, records, source_refs, operation_id):
        refuse(not isinstance(source_ref, dict) or not isinstance(records, list) or not isinstance(source_refs, list),
               'validation_error', 'Source records and references are required')
        self._admit({'run_ref': source_ref, 'source_refs': source_refs}, None)
        return self._put({'kind': 'source'}, source_ref, records, source_refs, operation_id)

    def capture_retention(self, run_ref, records, source_refs, operation_id):
        refuse(not isinstance(records, list) or not isinstance(source_refs, list),
               'validation_error', 'Presentation records and source references are required')
        self._admit({'run_ref': run_ref, 'source_refs': source_refs}, 'capture')
        return self._put({'kind': 'retention', 'purpose': 'presentation', 'overseer_origin': True},
                         run_ref, records, source_refs, operation_id)

    def _put(self, manifest, run_ref, records, source_refs, operation_id):
        refuse(not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 200,
               'validation_error', 'A bounded operation ID is required')
        body = _encoded(records)
        head = _encoded({**manifest, 'schema_version': 1, 'run_ref': run_ref, 'source_refs': source_refs,
                         'body_hash': content_hash(body)})
        key = content_hash(operation_id)
        with locks.lock(self.root, '.lock'):
            # Body first: a retry after an interruption finds it unchanged and adds the missing manifest.
            for name, data in ((key + '.body', body), (key + '.json', head)):
                if not os.path.lexists(self.root / name):
                    private_files.replace_entry(self.root, name, data, prefix='.capture-', chmod=False)
                else:
                    refuse(self._read(name) != data, 'operation_conflict',
                           'Archive operation was reused with different material')
            private_files.sync_folder(self.root)
        return {'provider': 'overseer_archive', 'id': key, 'content_hash': content_hash(head)}

    def _read(self, name):
        try:
            with os.fdopen(private_files.open_read(self.root, name), 'rb') as stream:
                return stream.read()
        except OSError as exc:
            raise DomainError('evidence_unavailable', 'Archived material is unavailable') from exc

    def _verified(self, name, digest, shape):
        data = self._read(name)
        refuse(content_hash(data) != digest, 'evidence_unavailable', 'Archived material failed integrity verification')
        try:
            value = json.loads(data)
        except ValueError as exc:
            raise DomainError('evidence_unavailable', 'Archived material is invalid') from exc
        refuse(not isinstance(value, shape), 'evidence_unavailable', 'Archived material is invalid')
        return value

    def _open(self, reference, kind, action, code, message):
        refuse(not isinstance(reference, dict) or set(reference) != {'provider', 'id', 'content_hash'}
               or reference['provider'] != 'overseer_archive' or not isinstance(reference['id'], str)
               or not re.fullmatch('[0-9a-f]{64}', reference['id']), 'validation_error', 'Invalid archive reference')
        manifest = self._verified(reference['id'] + '.json', reference['content_hash'], dict)
        refuse(manifest.get('kind') != kind, code, message)
        try:
            self._admit(manifest, action)
        except (ValueError, KeyError, TypeError) as exc:
            raise DomainError('evidence_unavailable', 'Archived material is invalid') from exc
        return {**manifest, 'records': self._verified(reference['id'] + '.body', manifest.get('body_hash'), list)}

    def get(self, reference):
        return self._open(reference, 'source', None, 'forbidden',
                          'Retained Overseer material is not extraction evidence')

    def get_retention(self, reference):
        return self._open(reference, 'retention', 'read', 'evidence_unavailable', 'Retained discussion is unavailable')
