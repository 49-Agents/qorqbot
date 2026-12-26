"""A long text that stands twice in one answer is written once; the second place says where the first stands and how it begins.

The last pass, so that the place it names is the one the reader sees.
"""
from ..mcp_presentation import RESULT_CHARACTER_BUDGET, serialize

# Reads that carry what people wrote, and that no program takes a text from.
READS = frozenset({"conversation_history_search", "signoffs_get", "signoffs_list", "tasks_get", "tasks_list",
                   "tasks_notes_list", "tasks_thread_get", "workflow_runs_list"})
# What a call was given and what it returned is data: it stands whole, also when a text beside it says the same.
DATA = frozenset({"arguments", "input", "output"})
TEXT_SIZE, BEGINNING = 120, 40      # characters


def shape(call, value):
    if call.operation not in READS:
        return value
    places, again = {}, 0

    def walk(item, where, field):
        nonlocal again
        if isinstance(item, dict):
            return {key: child if key in DATA else walk(child, f"{where}.{key}" if where else key, key)
                    for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child, f"{where}[{index}]", field) for index, child in enumerate(item)]
        # A title names its record, also for the Trace; a link or a token has no space.
        if not isinstance(item, str) or len(item) < TEXT_SIZE or " " not in item or field in ("title", "name"):
            return item
        if item not in places:
            places[item] = where
            return item
        again += 1
        return f'(same text as {places[item]}: "{" ".join(item[:BEGINNING].split())}…")'

    said = {**value, "data": walk(value.get("data"), "", "")}
    # An answer that is cut to size afterwards could lose the first copy.
    return said if again and len(serialize(said)) <= RESULT_CHARACTER_BUDGET else value
