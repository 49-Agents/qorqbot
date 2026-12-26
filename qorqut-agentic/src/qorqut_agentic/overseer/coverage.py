from uuid import uuid4

from ..util import ensure
from .records import array, canonical, get_record, must, mutate, namespace, obj, one, text, texts, uuid, valid, version
from .runs import admitted_run

_FIELDS = ("schema_version", "run_id", "frontier", "analyzed_sources", "pending_sources", "gaps", "complete", "next_cursor")


def _keys(refs, field):
    """The primary keys of source references in ``overseer_coverage_sources``."""
    array(refs, field)
    ensure(len(refs) <= 200, field + " may contain at most 200 source references")
    keys = []
    for ref in refs:
        names = ("provider", "kind", "record_id", "revision", "content_hash")
        obj(ref, "source_ref", (*names, "namespace"))
        texts(ref, "source_ref.", *names)
        place = ref["namespace"]
        namespace(place, "source_ref.namespace")
        keys.append((ref["provider"], ref["kind"], canonical({"kind": place["kind"], "project_id": place["project_id"]}),
                     ref["record_id"], ref["revision"], ref["content_hash"]))
    valid(len(set(keys)) == len(keys), field, "must not repeat an exact source reference")
    return keys


class Coverage:
    def __init__(self, ctx):
        self.ctx = ctx

    def record(self, record: dict, operation_id: str):
        obj(record, "coverage", _FIELDS)
        version(record)
        text(record["run_id"], "run_id")
        frontier = record["frontier"]
        obj(frontier, "frontier", ("snapshot_id", "captured_at", "providers"))
        uuid(frontier["snapshot_id"], "frontier.snapshot_id")
        text(frontier["captured_at"], "frontier.captured_at")
        array(frontier["providers"], "frontier.providers")
        for provider in frontier["providers"]:
            obj(provider, "frontier.provider", ("provider", "anchor"))
            text(provider["provider"], "frontier.provider.provider")
        analyzed, pending = (_keys(record[field], field) for field in ("analyzed_sources", "pending_sources"))
        valid(not set(analyzed) & set(pending), "pending_sources", "must not overlap analyzed_sources")
        array(record["gaps"], "gaps")
        valid(isinstance(record["complete"], bool), "complete")
        if record["next_cursor"] is not None:
            text(record["next_cursor"], "next_cursor")
        valid(not record["complete"] or not (pending or record["gaps"] or record["next_cursor"]), "complete",
              "requires no pending sources, gaps, or continuation")
        valid(set(record) <= set(_FIELDS), "coverage", "contains unknown fields")

        def write(conn):
            admission = admitted_run(conn, record["run_id"], "extraction")
            must(admission, "owner_input_required", "admitted extraction run is required")
            saved = {**record, "id": str(uuid4()), "created_at": self.ctx.now(),
                     "created_by": admission["invocation"]["executor"]["actor_id"]}
            conn.execute("INSERT INTO overseer_coverage VALUES (?,?)", (saved["id"], canonical(saved)))
            conn.executemany("INSERT INTO overseer_coverage_sources VALUES (?,?,?,?,?,?,?)",
                             [(saved["id"], *key) for key in analyzed])
            return saved
        return mutate(self.ctx, operation_id, "coverage.record", record, write)

    def get(self, id: str | None = None, source_refs: list | None = None):
        ensure((id is None) != (source_refs is None), "supply exactly one of id or source_refs")
        if id is not None:
            return get_record(self.ctx, "overseer_coverage", id)
        keys = _keys(source_refs, "source_refs")
        with self.ctx.store.reader() as conn:
            found = [one(conn, "SELECT MIN(coverage_id) FROM overseer_coverage_sources WHERE provider=? AND kind=? AND "
                         "namespace=? AND record_id=? AND revision=? AND content_hash=?", *key)[0] for key in keys]
        return {"analyzed_sources": [ref for ref, coverage_id in zip(source_refs, found) if coverage_id],
                "receipts": [{"type": "coverage", "id": item} for item in sorted(set(found) - {None})]}
