"""Owner dashboard browsing and editing of the authored agentic layer."""
import base64
import hashlib
import logging
from functools import partial

import anyio
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.authoring import MAX_FILE_BYTES
from qorqut_agentic.files import DiskSource, split_path
from qorqut_agentic.layout import AREAS, editable, require_editable
from qorqut_agentic.util import load_yaml
from qorqut.agentic.editor_checks import check_change
from qorqut.errors import domain_error_from_agentic
from qorqut.agentic import editor_recovery
from qorqut_operations.contracts import DomainError, OperationResult
from qorqut.transport.results import response

PROTECTED = frozenset(('roles', 'operations', 'overseer'))
AUTHOR = {'name': 'Owner', 'email': 'owner@localhost'}
LOG = logging.getLogger(__name__)


def matches(parts):
    return parts[:2] == ['root', 'agentic-layer']


def _path(path):
    parts = split_path(path)
    if parts[0] not in AREAS or len(parts) < 2:
        raise DomainError('not_found', 'File is outside the agentic areas')
    return parts


def _text(data):
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _extension(source, parts):
    if len(parts) < 2 or parts[0] != 'plugins':
        return None
    manifest = '/'.join(parts[:2]) + '/agentic.yaml'
    if manifest not in source.files:
        return None
    try:
        raw = _text(source.read(manifest))
        value = load_yaml(raw) if raw is not None else None
        native = value.get('native') if isinstance(value, dict) else None
        extension = native.get('extension') if isinstance(native, dict) else None
        return extension if isinstance(extension, str) and extension else None
    except ValueError:
        return None


def tree(layer):
    with layer.catalog.ctx.store.lock(exclusive=False):
        layer.catalog.ctx.require_no_recovery(publications_only=True)
        source = DiskSource(layer.catalog.ctx.tree)
        areas = {area: {'name': area, 'path': area, 'type': 'folder', 'protected': area in PROTECTED,
                        'children': []} for area in AREAS}
        folders = {area: node for area, node in areas.items()}
        for path, info in sorted(source.files.items()):
            parts = path.split('/')
            if parts[0] not in areas:
                continue
            # Validate names before offering them as addressable files.
            try:
                split_path(path)
            except AgenticError:
                continue
            for index in range(1, len(parts) - 1):
                folder_path = '/'.join(parts[:index + 1])
                if folder_path not in folders:
                    node = {'name': parts[index], 'path': folder_path, 'type': 'folder', 'children': []}
                    if index == 1 and parts[0] == 'plugins':
                        node['extension'] = _extension(source, parts)
                    folders[folder_path] = node
                    folders['/'.join(parts[:index])]['children'].append(node)
            parent = folders['/'.join(parts[:-1])]
            parent['children'].append({'name': parts[-1], 'path': path, 'type': 'file', 'size': info.size,
                                       'editable': editable(path), 'text': _text(source.read(path)) is not None})
        return {'areas': list(areas.values())}


def read_file(layer, path):
    parts = _path(path)
    with layer.catalog.ctx.store.lock(exclusive=False):
        layer.catalog.ctx.require_no_recovery(publications_only=True)
        source = DiskSource(layer.catalog.ctx.tree)
        if path not in source.files:
            raise DomainError('not_found', 'File does not exist')
        data = source.read(path)
        content = _text(data)
        result = {'path': path, 'sha256': hashlib.sha256(data).hexdigest(), 'editable': editable(path),
                  'extension': _extension(source, parts), 'text': content is not None}
        if content is not None:
            result['content'] = content
        return result


def _require_clean_path(layer, path):
    status = layer.history.git.run(['status', '--porcelain=v1', '-z', '--untracked-files=all', '--', path])
    if status.stdout:
        raise DomainError('revision_conflict', 'This file has uncommitted changes in the layer')
    # check-ignore does not take the literal paths that every Git call here uses; a dry-run add answers the same.
    if layer.history.git.run(['add', '--dry-run', '--ignore-missing', '--', path], ok_codes=(0, 1)).returncode:
        raise DomainError('validation_error', 'Git ignores this file, so the editor cannot record a change to it',
                          details={'path': path})


def _apply_and_commit(layer, principal_id, path, op, before, after, mode, action, by_agent=None):
    """``by_agent`` is why an agent's change, one the owner approved, is made; the commit's author stays the editor's."""
    if before is not None and len(before) > MAX_FILE_BYTES:
        raise DomainError('validation_error', 'The original file is too large to restore',
                          details={'path': path, 'limit': MAX_FILE_BYTES})
    attribution = {'actor_id': principal_id, 'actor_kind': 'agent' if by_agent else 'human',
                   'reason': by_agent or 'Owner ' + action + ' in the dashboard', 'source_refs': []}
    before_head = layer.history._head()
    record = editor_recovery.begin(layer, path, action, before, after, mode, before_head)
    try:
        result = layer.authoring.apply(attribution, [op])
    except Exception:
        if editor_recovery.original_matches(layer, path, before, mode):
            editor_recovery.clear(layer, record)
        raise
    if not result['changed']:
        editor_recovery.clear(layer, record)
        return
    record['change_id'] = result['change']['change_id']
    editor_recovery.update(layer, record)
    try:
        # The subject is what recovery recognizes the commit by; the reason follows as its body.
        message = 'Owner ' + action + ': ' + path + ('\n\n' + by_agent if by_agent else '')
        layer.history.commit(message, paths=[path], author=AUTHOR)
    except Exception as error:
        outcome = editor_recovery.classify(layer, record)
        if outcome == 'link':
            LOG.exception('Agentic layer commit completed but bookkeeping failed for %s', path)
            return
        if outcome == 'conflict':
            raise DomainError('internal_error', 'The commit failed and the file or its staged state was changed meanwhile',
                              details={'path': path}) from error
        try:
            conflict = editor_recovery._recover(layer)
        except Exception as rollback_error:
            LOG.exception('Agentic layer rollback failed for %s', path)
            raise DomainError('internal_error', 'The commit failed and rollback was incomplete',
                              details={'path': path}) from rollback_error
        if conflict or (outcome == 'obsolete' and layer.history._head() != before_head):
            raise DomainError('internal_error', 'The commit failed and the file or its staged state was changed meanwhile',
                              details={'path': path}) from error
        raise DomainError('internal_error', 'The file could not be committed; nothing was changed',
                          details={'path': path}) from error
    editor_recovery.clear(layer, record)


def require_recovered(layer):
    path = editor_recovery.recover(layer)
    if path is not None:
        raise DomainError('recovery_conflict', 'An interrupted change to ' + path + ' could not be finished or undone; '
                          'restore that file first', details={'path': path})


def _try_recover(layer):
    """Finish an interrupted change before answering. A read still answers when that is not possible."""
    try:
        editor_recovery.recover(layer)
    except Exception:
        LOG.exception('Agentic layer editor recovery failed')


def save_file(layer, principal_id, body, view=None, by_agent=None):
    path, content, expected = body['path'], body['content'], body['expected_sha256']
    _path(path)
    require_editable([path])
    if not isinstance(content, str):
        raise DomainError('validation_error', 'content must be a string')
    try:
        encoded = content.encode('utf-8')
    except UnicodeEncodeError:
        raise DomainError('validation_error', 'content must be valid UTF-8') from None
    # Keep apply and its path commit under the layer's reentrant cross-process lock.
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        _require_clean_path(layer, path)
        current = read_file(layer, path)
        if not current['text']:
            raise DomainError('validation_error', 'This file is not UTF-8 text')
        op = {'op': 'edit', 'path': path, 'expected_sha256': expected,
              'content_base64': base64.b64encode(encoded).decode('ascii')}
        check_change(layer, view, op)
        mode = layer.catalog.ctx.tree.mode(path)
        _apply_and_commit(layer, principal_id, path, op, current['content'].encode('utf-8'), encoded, mode, 'edit',
                          by_agent)
    return {'sha256': hashlib.sha256(encoded).hexdigest()}


def create_file(layer, principal_id, body, view=None, by_agent=None):
    path, content = body['path'], body['content']
    split_path(path)
    require_editable([path])
    if not isinstance(content, str) or not content.strip():
        raise DomainError('validation_error', 'content must be a non-empty string')
    try:
        encoded = content.encode('utf-8')
    except UnicodeEncodeError:
        raise DomainError('validation_error', 'content must be valid UTF-8') from None
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        if layer.catalog.ctx.tree.kind(path) != 'missing':
            raise DomainError('revision_conflict', 'A file already exists at this path', details={'path': path})
        _require_clean_path(layer, path)
        op = {'op': 'create', 'path': path, 'content_base64': base64.b64encode(encoded).decode('ascii')}
        check_change(layer, view, op)
        _apply_and_commit(layer, principal_id, path, op, None, encoded, None, 'create', by_agent)
    return {'sha256': hashlib.sha256(encoded).hexdigest()}


def delete_file(layer, principal_id, body, view=None, by_agent=None):
    path, expected = body['path'], body['expected_sha256']
    split_path(path)
    require_editable([path])
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        _require_clean_path(layer, path)
        read_file(layer, path)
        before = layer.catalog.ctx.tree.read(path)
        mode = layer.catalog.ctx.tree.mode(path)
        op = {'op': 'delete', 'path': path, 'expected_sha256': expected}
        check_change(layer, view, op)
        _apply_and_commit(layer, principal_id, path, op, before, None, mode, 'delete', by_agent)
    return {'deleted': True}


def domain_error(error, create=False):
    """An ``AgenticError`` of an editor operation as the host reports it. ``create``: the operation was a file creation."""
    if error.code == 'conflict':
        if create:
            return DomainError('revision_conflict', 'A file already exists at this path', details=error.details)
        return DomainError('revision_conflict', error.message, retryable=True, details=error.details)
    if error.code == 'protected_agentic_area':
        return DomainError('forbidden', error.message, details=error.details)
    if error.code == 'unsafe_path':
        return DomainError('validation_error', error.message, details=error.details)
    return domain_error_from_agentic(error)


async def route(runtime, request, context, parts, request_id):
    from qorqut.transport.http import checked_fields, read_json
    layer = runtime.agentic_layer
    view = getattr(runtime, 'agentic_view', None)
    try:
        if request.method == 'GET':  # Each write recovers under its own lock.
            await anyio.to_thread.run_sync(partial(_try_recover, layer))
        if request.method == 'GET' and parts == ['root', 'agentic-layer', 'tree']:
            if request.query_params:
                raise DomainError('validation_error', 'Unknown query parameter')
            value = await anyio.to_thread.run_sync(partial(tree, layer))
        elif request.method == 'GET' and parts == ['root', 'agentic-layer', 'file']:
            query = request.query_params.multi_items()
            if len(query) != 1 or query[0][0] != 'path':
                raise DomainError('validation_error', 'A single path is required')
            value = await anyio.to_thread.run_sync(partial(read_file, layer, query[0][1]))
        elif request.method == 'POST' and parts == ['root', 'agentic-layer', 'file']:
            body = await read_json(request, limit=24 * 1024 * 1024)
            checked_fields(body, {'path', 'content', 'expected_sha256'}, {'path', 'content', 'expected_sha256'})
            value = await anyio.to_thread.run_sync(partial(save_file, layer, context.principal_id, body, view))
        elif request.method == 'POST' and parts == ['root', 'agentic-layer', 'file', 'create']:
            body = await read_json(request, limit=24 * 1024 * 1024)
            checked_fields(body, {'path', 'content'}, {'path', 'content'})
            value = await anyio.to_thread.run_sync(partial(create_file, layer, context.principal_id, body, view))
        elif request.method == 'POST' and parts == ['root', 'agentic-layer', 'file', 'delete']:
            body = await read_json(request, limit=24 * 1024 * 1024)
            checked_fields(body, {'path', 'expected_sha256'}, {'path', 'expected_sha256'})
            value = await anyio.to_thread.run_sync(partial(delete_file, layer, context.principal_id, body, view))
        else:
            raise DomainError('not_found', 'Agentic layer endpoint is unavailable')
    except AgenticError as error:
        raise domain_error(error, create=parts == ['root', 'agentic-layer', 'file', 'create']) from error
    result = response(OperationResult.ok(value, request_id=request_id))
    result.headers['Cache-Control'] = 'private, no-store'
    return result
