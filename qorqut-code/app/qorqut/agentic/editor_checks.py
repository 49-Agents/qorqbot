"""Checks the dashboard editor runs on a proposed change before anything is written."""
import base64
import hashlib
import posixpath
import re
from types import SimpleNamespace

from qorqut_agentic.catalog import load_catalog
from qorqut_agentic.files import DiskSource, OverlaySource
from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import email_guidance
from qorqut.catalog.packages import parse_yaml, skill_file_problem, skill_metadata_problem

from .layout_inspection import catalog_issues
from .support import ImportFailure, relative

PREFERENCES_REF = 'user-preferences/preferences'
PREFERENCES_ROOT = 'user-preferences/SKILL.md'
PREFERENCES_FILES = ('user-preferences/agentic.yaml', PREFERENCES_ROOT)
FRONTMATTER = re.compile(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)', re.S)


def check_change(layer, view, op):
    """Refuse an authoring operation that would leave the layer unusable. Call under the layer lock."""
    path = op['path']
    current = layer.catalog.ctx.tree.read(path)
    if (None if current is None else hashlib.sha256(current).hexdigest()) != op.get('expected_sha256'):
        return  # Authoring answers the stale or existing file with its conflict.
    after = None if op['op'] == 'delete' else base64.b64decode(op['content_base64'])
    if after is not None:
        _check_path(path)
    proposed = OverlaySource(DiskSource(layer.catalog.ctx.tree), {path: after})
    if path in PREFERENCES_FILES:
        _check_preferences(proposed)
    if view is not None:
        _check_plugin_skills(view, proposed, path)


def _check_path(path):
    """The installer's own path rules; a file it cannot take in stops managed updates."""
    try:
        relative(path)
    except ImportFailure as error:
        raise DomainError('validation_error', error.message, details={'path': path}) from error
    if len(path.split('/')) > 64:
        raise DomainError('validation_error', 'The path is more than 64 names deep', details={'path': path})


def _check_preferences(proposed):
    files = {PREFERENCES_ROOT: proposed.read(PREFERENCES_ROOT)} if PREFERENCES_ROOT in proposed.files else {}
    issues = [issue for issue in catalog_issues(load_catalog(proposed), files,
                                                required_refs={PREFERENCES_REF: ('skill', PREFERENCES_ROOT)})
              if PREFERENCES_REF == issue['entry_ref'] or issue.get('package_id') == 'user-preferences']
    if issues:
        raise DomainError('validation_error', 'User preferences must stay a non-empty skill at ' + PREFERENCES_ROOT,
                          details={'issues': issues[:20]})


def _plugin_skills(view):
    """``(email, name, entry ref, package folder, entry path)`` of each plugin skill the installation binds."""
    for (kind, native_id), binding in view._bindings.items():
        if kind != 'plugin' or binding['template']:
            continue
        email = email_guidance.is_package(SimpleNamespace(kind=kind, id=native_id))
        for skill in binding.get('skills', ()):
            ref = skill['canonical_entry']
            yield (email, 'qorqut-plugin-' + skill['native_skill_id'], ref,
                   view._packages[ref.split('/', 1)[0]]['path'], view._entries[ref]['path'])


def _check_plugin_skills(view, proposed, path):
    """Hold the bound plugin skill that a write touches, as it would be afterwards, to the rules of a managed skill."""
    for email, name, ref, package, entry_path in _plugin_skills(view):
        root_path, manifest = package + '/' + entry_path, package + '/agentic.yaml'
        folder = posixpath.dirname(root_path) + '/'
        if path == manifest:
            entry = load_catalog(proposed).entries.get(ref)
            if entry is None or entry.kind != 'skill' or entry.root_path != root_path:
                raise DomainError('validation_error', f'{name} must stay a skill at {root_path}',
                                  details={'path': path})
        elif not path.startswith(folder):
            continue
        if root_path not in proposed.files:
            raise DomainError('validation_error', f'{name} must stay a skill at {root_path}', details={'path': path})
        if path not in proposed.files:
            continue  # Removing a resource is how a bad one is cleaned up.
        for item in sorted(proposed.files):
            if not item.startswith(folder) or item == manifest:
                continue
            data = proposed.read(item)
            if email:
                data = _render_email(view, data, item)
            problem = skill_file_problem(item, data, in_skill=item[len(folder):])
            if not problem and item == root_path:
                problem = _metadata_problem(data, name, item)
            if problem:
                raise DomainError('validation_error', problem, details={'path': item})


def _render_email(view, data, path):
    try:
        return email_guidance.render(data, None, agentic_view=view)
    except UnicodeDecodeError as error:
        raise DomainError('validation_error', f'Email skill file is not UTF-8: {path}', details={'path': path}) from error
    except DomainError as error:
        raise DomainError('validation_error', error.message, details={'path': path}) from error


def _metadata_problem(data, name, path):
    try:
        match = FRONTMATTER.match(data.decode('utf-8'))
        return skill_metadata_problem(parse_yaml(match[1]) if match else None, name, path)
    except (DomainError, TypeError, UnicodeDecodeError):  # Not text, unreadable YAML, or a list where one value belongs.
        return f'Procedure-only skill has unsupported frontmatter: {path}'
