from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from ...controlled import GRAPH
from ..queue.queue import EDIT_PREFIX as PREFIX
from ..queue.schema import ATTEMPTS, INPUTS, abort

EXECUTION = GRAPH.EXECUTION
METADATA = {"kind": "graph_edit", "title": "Explicit graph edit", "origin": "controlled_caller"}

# The statements below are stored schema text: every character, line breaks included, is fixed.
EDITS = "context_graph_edits"
_HEX = "NOT GLOB '*[^0-9a-f]*'"
_PATH = "json_extract(NEW.payload_json, '$.path')"


def _json(name, kind):
    return f"{name} TEXT NOT NULL CHECK (json_valid({name}) AND json_type({name}) = '{kind}')"


def _delegated(name):
    value = f"NEW.attribution_json, '$.delegation.{name}'"
    return f"""json_type({value}) = 'text'
    AND length(json_extract({value})) = 36
    AND json_extract({value}) NOT GLOB '*[^0-9a-f-]*'"""


def _other_event(input_id):
    return f"""
WHEN NEW.context_event_id IS NOT NULL AND (
     EXISTS (SELECT 1 FROM {EDITS} g WHERE g.reserved_event_id = NEW.context_event_id AND g.input_id != {input_id})
  OR EXISTS (SELECT 1 FROM {EDITS} g WHERE g.input_id = {input_id} AND g.reserved_event_id != NEW.context_event_id))"""


SCHEMA = (
    f"""CREATE TABLE {EDITS} (
    input_id TEXT PRIMARY KEY CHECK (length(input_id) = 36) REFERENCES {INPUTS}(id) DEFERRABLE INITIALLY DEFERRED,
    reserved_event_id TEXT NOT NULL UNIQUE
        CHECK (length(reserved_event_id) = 5 AND reserved_event_id NOT GLOB '*[^a-z0-9]*'),
    plan_digest TEXT NOT NULL CHECK (length(plan_digest) = 64 AND plan_digest {_HEX}),
    expected_revision TEXT NOT NULL CHECK (length(expected_revision) IN (40, 64) AND expected_revision {_HEX}),
    {_json('plan_json', 'object')},
    {_json('attribution_json', 'object')},
    {_json('targets_json', 'array')},
    CHECK (json_extract(plan_json, '$.expected_revision') = expected_revision)
)""",
    abort("context_graph_edits_new_binding", f"""INSERT ON {EDITS}
WHEN EXISTS (SELECT 1 FROM {INPUTS} i WHERE i.id = NEW.input_id)
  OR EXISTS (SELECT 1 FROM {INPUTS} i WHERE i.context_event_id = NEW.reserved_event_id)
  OR EXISTS (SELECT 1 FROM {ATTEMPTS} a WHERE a.context_event_id = NEW.reserved_event_id)""",
          "A graph-edit binding is created before its own new input and with an event ID nothing used"),
    abort("context_graph_edits_delegation", f"""INSERT ON {EDITS}
WHEN NOT COALESCE(json_type(NEW.attribution_json, '$.delegation') = 'null' OR (
        json_type(NEW.attribution_json, '$.delegation') = 'object'
    AND json_extract(NEW.attribution_json, '$.principal_kind') = 'agent'
    AND (SELECT COUNT(*) FROM json_each(NEW.attribution_json, '$.delegation')) = 3
    AND {_delegated('binding_id')}
    AND {_delegated('assignment_id')}
    AND json_type(NEW.attribution_json, '$.delegation.generation') = 'integer'
    AND json_extract(NEW.attribution_json, '$.delegation.generation') >= 1), 0)""",
          "A graph-edit binding records a closed delegation: null, or exactly its binding, assignment and generation"),
    abort("context_graph_edits_immutable", f"UPDATE ON {EDITS}", "A graph-edit binding is immutable"),
    abort("context_graph_edits_keep", f"DELETE ON {EDITS}", "Graph-edit bindings are retained"),
    abort("context_graph_edits_controlled_inputs", f"""INSERT ON {INPUTS}
WHEN (substr({_PATH}, 1, {len(PREFIX)}) = '{PREFIX}'
        OR EXISTS (SELECT 1 FROM {EDITS} x WHERE x.input_id = NEW.id))
  AND NOT EXISTS (SELECT 1 FROM {EDITS} g
    WHERE g.input_id = NEW.id AND NEW.input_kind = 'general' AND NEW.operation = 'add' AND NEW.state = 'queued'
      AND NEW.context_event_id IS NULL AND NEW.attempt = 0
      AND {_PATH} = '{PREFIX}' || g.reserved_event_id || '.txt'
      AND json_extract(NEW.payload_json, '$.submitted_by') = NEW.submitted_by
      AND json_extract(g.attribution_json, '$.principal_id') = NEW.submitted_by
      AND (SELECT COUNT(*) FROM json_each(NEW.payload_json)) = 5
      AND (SELECT COUNT(*) FROM json_each(NEW.payload_json, '$.metadata')) = 3
      AND json_extract(NEW.payload_json, '$.metadata.kind') = 'graph_edit'
      AND json_extract(NEW.payload_json, '$.metadata.title') = 'Explicit graph edit'
      AND json_extract(NEW.payload_json, '$.metadata.origin') = 'controlled_caller')""",
          "Controlled graph-edit paths hold only the input of their own graph-edit binding"),
    abort("context_graph_edits_input_event", f"UPDATE OF context_event_id ON {INPUTS}{_other_event('NEW.id')}",
          "A graph edit uses exactly its reserved Context event ID, which no other input may use"),
    abort("context_graph_edits_attempt_event", f"INSERT ON {ATTEMPTS}{_other_event('NEW.input_id')}",
          "A graph-edit attempt carries exactly its reserved Context event ID, which no other input may use"))


def storage_contribution() -> StorageContribution:
    return StorageContribution("context-graph-edits", {EDITS: TableSpec(("input_id",), None, False, None)}, {}, SCHEMA,
                               required_tables=frozenset({INPUTS, ATTEMPTS}))
