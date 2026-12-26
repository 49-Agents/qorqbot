from qorqut_operations.history_exports import Integer, TableExport, Text

EXPORTS = (TableExport("context_entities", {
    **{name: Text() for name in ("project_id", "id", "label", "url")}, "archived": Integer(), "revision": Integer(),
    "created_at": Text(), "updated_at": Text()}, ("project_id", "id")),)
