"""Complete a visible Signoff's unique id prefix before an operation is routed or hashed."""
from dataclasses import replace
import re

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.references import _bound

# Any stored Signoff id is accepted as written (most are UUIDs; imported ones are words such as "pending"). A value
# that is not an existing id completes as a unique prefix only when it reads as one: six or more hex characters,
# hyphens at a UUID's positions. A public id is translated to the internal id before this runs.
SIGNOFF_ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
PREFIX = re.compile(r'^(?:[0-9a-f]{6,8}|[0-9a-f]{8}-[0-9a-f]{1,4}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{1,4}|'
                    r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{1,4}|'
                    r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{1,12})$')
UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def complete_signoff_id(operation, previous=None, *, timeline_filer=None):
    """A complete_references hook; preserve the operation's ordinary routing after expanding the id."""
    def complete(app, ctx, arguments, uow):
        if previous is not None:
            arguments = previous(app, ctx, arguments, uow)
        value = arguments.get('signoff_id')
        if not isinstance(value, str):
            return arguments
        prefix = value.lower()
        if UUID.fullmatch(prefix):
            return {**arguments, 'signoff_id': prefix} if prefix != value else arguments
        # A page must identify an exact snapshot. Public names have already been
        # translated, so a typo that resembles a UUID prefix must not open a different brief.
        if "brief_cursor" in arguments:
            return arguments
        # An existing id (an imported word id included) is used as written, and a value that is neither an id nor a
        # prefix keeps the operation's own not_found.
        if uow.connection.execute('SELECT 1 FROM signoffs WHERE id=?', (value,)).fetchone() or not PREFIX.fullmatch(prefix):
            return arguments
        if timeline_filer is not None:
            timeline_filer(ctx, uow)
        bound, only = _bound(app, ctx, uow)
        selected = ctx.project_id if ctx.project_id is not None else arguments.get('review_project_id') or ctx.review_project_id
        if bound:
            selected, restricted = only, True
        elif selected is not None:
            restricted = True
        elif timeline_filer is not None:
            restricted = False
        elif arguments.get('scope') == 'global':
            selected, restricted = None, True
        elif arguments.get('scope') == 'project':
            return fail([], False)
        else:
            restricted = False
        projects = {row['id'] for row in uow.connection.execute(
            "SELECT id FROM projects WHERE archived_at IS NULL") if row['id'] in ctx.allowed_project_ids}
        descriptor = app.registry.get(operation)
        # Apply the operation's own scope and visibility rules; some writes can reach a Signoff without
        # the separate signoffs_get grant, while conversations and source links explicitly require it.
        read_required = operation in {'signoffs_notes_list', 'signoffs_comment', 'signoffs_source_link',
                                      'signoffs_source_unlink', 'signoffs_input_answer_delegated'}
        read_required |= (ctx.project_id is None and 'scope' not in arguments and
                          'review_project_id' not in arguments and ctx.review_project_id is None and
                          operation in {'signoffs_get', 'signoffs_notes_list', 'signoffs_comment',
                                        'signoffs_attention_set', 'signoffs_input_cancel',
                                        'signoffs_source_link', 'signoffs_source_unlink', 'signoffs_reject'})
        scope_checks = {}

        def visible(row, project):
            if timeline_filer is not None:
                return (row['proposer_principal_id'] == ctx.principal_id and row['category'] == 'input_request'
                        and row['input_kind'] == 'question')
            if project not in scope_checks:
                scoped = replace(ctx, project_id=project, review_project_id=project)
                namespace = 'project:' + project if project else 'global'
                try:
                    scoped = app.signoffs._context(scoped, uow)
                    if read_required:
                        app.authorize(scoped, app.registry.get('signoffs_get'), (), uow, namespace=namespace)
                    scope_checks[project] = app.signoffs._visibility(scoped, uow)
                except DomainError:
                    scope_checks[project] = None
            check = scope_checks[project]
            if check is None:
                return False
            where, params = check
            return bool(uow.connection.execute('SELECT 1 FROM signoffs s WHERE ' + where +
                ' AND s.id=? AND s.review_project_id IS ?', [*params, row['signoff_id'], project]).fetchone())

        def collect(prefix_only):
            sql = ("SELECT id AS signoff_id, review_project_id, proposer_principal_id, category, "
                   "json_extract(preview_json, '$.input.kind') AS input_kind, "
                   "json_extract(preview_json, '$.title') AS title FROM signoffs ")
            params = ()
            if prefix_only:
                sql += 'WHERE lower(id) LIKE ? '
                params = (prefix + '%',)
            sql += 'ORDER BY updated_at DESC, id DESC'
            candidates = []
            for row in uow.connection.execute(sql, params):
                identity, project = row['signoff_id'], row['review_project_id']
                if ((restricted and project != selected) or
                        (project not in projects if project is not None else 'read_global_context' not in ctx.global_capabilities)):
                    continue
                scoped = replace(ctx, project_id=None if timeline_filer is not None else project,
                                 review_project_id=None if timeline_filer is not None else project)
                namespace = 'global' if timeline_filer is not None or project is None else 'project:' + project
                if (namespace == 'global' and 'global' not in descriptor.scope_kinds
                        or namespace != 'global' and 'project' not in descriptor.scope_kinds):
                    continue
                if not visible(row, project):
                    continue
                try:
                    app.authorize(scoped, descriptor, (), uow, namespace=namespace,
                                  arguments={**arguments, 'signoff_id': identity} if ctx.delegation_assignment_id else None)
                except DomainError:
                    continue
                candidates.append((identity, ' '.join(str(row['title'] or 'Untitled').splitlines())))
                if len(candidates) == 10:
                    break
            return candidates

        matches = collect(True)
        if len(matches) == 1:
            return {**arguments, 'signoff_id': matches[0][0]}
        return fail(matches if matches else collect(False), bool(matches))
    return complete


def fail(candidates, ambiguous):
    options = [f'{identity} — {title}' for identity, title in candidates[:10]]
    if ambiguous:
        message = 'Signoff id is ambiguous. Matching Signoffs:'
        code = 'ambiguous_id'
    else:
        message = 'Signoff does not exist in a scope you can reach. Recent Signoffs:'
        code = 'not_found'
    if options:
        message += '\n' + '\n'.join(options)
    raise DomainError(code, message, details={'options': options})
