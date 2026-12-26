from .records import Proposals, array, obj, record_once, sources, text, texts, uuid, valid, version


def _refuse_bodies(value):
    if isinstance(value, dict):
        valid(not {"body", "content", "source_text"} & value.keys(), "sources",
              "must contain references, not source bodies")
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            _refuse_bodies(child)


def validate(record):
    fields = {"schema_version", "id", "summary", "sources", "suggested_improvement", "created_at", "created_by"}
    obj(record, "outside", fields)
    valid(record.keys() == fields, "outside", "must contain exactly the defined fields")
    version(record)
    uuid(record["id"], "id")
    texts(record, "", "summary", "created_at", "created_by")
    valid(len(record["summary"]) <= 8000, "summary", "must be at most 8000 characters")
    improvement = record["suggested_improvement"]
    if improvement is not None:
        text(improvement, "suggested_improvement")
        valid(len(improvement) <= 8000, "suggested_improvement", "must be at most 8000 characters")
    array(record["sources"], "sources")
    valid(1 <= len(record["sources"]) <= 100, "sources", "must contain 1 to 100 references")
    _refuse_bodies(record["sources"])
    sources(record["sources"])


class Outside(Proposals):
    _table = "outside_deltas"

    def record(self, record: dict, operation_id: str):
        validate(record)
        return record_once(self.ctx, operation_id, "outside.record", record, self._table, "created_at", "created_by",
                           message="outside record ID already exists")
