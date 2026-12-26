from . import controlled
from .controlled import GRAPH, kind, object_id, object_ids

FORMAT, PREFIX = GRAPH.FORMAT, GRAPH.PREFIX
source_path, normalize, canonical = GRAPH.source_path, GRAPH.normalize, GRAPH.canonical


def load(content):
    return GRAPH.load(content)


def marker(plan):
    return GRAPH.marker(plan)


def stage(context, event_id, operation):
    controlled.stage(context, event_id, operation)
