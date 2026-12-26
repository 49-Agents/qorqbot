from qorqut_operations.history_exports import Arr, Boolean, Integer, Obj, StructuredField, Text, declared_json

# Notes on personal WhatsApp and Slack sends quote their recipient or text, so they stay in SQLite.
_PERSONAL_SENDS = ('whatsapp_send', 'whatsapp_send_file', 'slack_send', 'imessage_send')
_PERSONAL_SIGNOFFS = 'SELECT id FROM signoffs WHERE operation_name IN (?, ?, ?, ?)'


def _closed(**fields):
    schema = Obj(fields=fields)
    return StructuredField(schema, declared_json(schema))


def action_snapshot():
    optional = Text(nullable=True)
    return _closed(
        text=Text(), category=optional, origin=Text(), withdrawn=Boolean(),
        project_ids=Arr(item=Text(), max_items=10000),
        tag_snapshots=Arr(item=Obj(fields={'id': Text(), 'name': Text(), 'project_id': optional}), max_items=10000),
        occurred=Obj(fields={'at': Text(), 'date': optional, 'hour': Integer(nullable=True), 'precision': Text(),
                             'time_zone': Text()}))


def attribution():
    # All nullable: migrated comments can lack a relay kind, which is not to be invented.
    return _closed(**{key: Text(nullable=True)
                      for key in ('kind', 'owner_id', 'agent_id', 'statement_text', 'report_text')})


def public_signoff_notes(uow, request):
    return request.select(uow, f'signoff_id NOT IN ({_PERSONAL_SIGNOFFS})', _PERSONAL_SENDS)


def public_message_attributions(uow, request):
    return request.select(uow, "message_type = 'signoff' AND message_id IN ("
                          f'SELECT id FROM signoff_notes WHERE signoff_id NOT IN ({_PERSONAL_SIGNOFFS}))',
                          _PERSONAL_SENDS)


def failed_routine_runs(uow, request):
    return request.select(uow, 'state = ?', ('failed',))
