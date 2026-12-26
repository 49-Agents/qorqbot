from qorqut_operations.history_exports import Integer, TableExport, Text


def _export(table, key, **columns):
    """``columns`` gives the type of each column that is not required text."""
    return TableExport(table, {name: columns.get(name, Text()) for name in _COLUMNS[table].split()}, key)


_COLUMNS = {
    "relationships": "project_id id from_type from_id to_type to_id role context revision created_at updated_at created_by",
    "context_reviews": "project_id id relationship_id item_type item_id source_type source_id source_token relationship_revision "
                       "result explanation actor_id prepared_at created_at",
    "context_review_states": "project_id relationship_id item_type item_id review_id revision created_at updated_at",
}
EDGE_EXPORTS = (_export("relationships", ("project_id", "id"), revision=Integer(), project_id=Text(nullable=True),
                        created_by=Text(nullable=True)),)
REVIEW_EXPORTS = (
    _export("context_reviews", ("project_id", "id"), relationship_revision=Integer()),
    _export("context_review_states", ("project_id", "relationship_id", "item_type", "item_id"), revision=Integer()))
