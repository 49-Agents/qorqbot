from bisect import bisect_right
from collections import Counter
import json
import math
from pathlib import Path
import random
import re

from .schema import encode, ensure, refuse
from .tools import obj, validate

INSTRUCTIONS = (Path(__file__).parent / "prompts/bootstrap.md").read_text()
SELECTION_SCHEMA = obj({"node_ids": {"type": "array", "items": {"type": "string"}}}, ["node_ids"])
INVITATION = "Feel free to explore the context base yourself."

CANDIDATE_LIMIT = 100
CARD_BYTES = 1024       # encoded
CARD_SUMMARY = 400      # characters
EXACT_LENGTHS = (3, 80)  # characters of an attribute value that can name a node
EXACT_SHARED = 10       # a value held by more nodes than this names none of them
HUB_LIMIT = 20
QUERY_WORDS = 400       # the rarest distinct source words that score candidates
BM25_K1, BM25_B = 1.2, 0.75
NOTE_SAMPLE = 40
NOTE_EXCERPT = 600      # characters


def _words(value):
    return [word for word in re.findall(r"[^\W_]+", value.casefold()) if len(word) >= 3]


def tokens(value):
    return set(_words(value))


def _source(source_change):
    return "\n".join(source_change[version] or "" for version in ("before", "after")).casefold()


def _strings(record):
    return [value for values in record["attributes"].values() for value in values if isinstance(value, str)]


def rank(snapshot, source_change):
    """``(ordered, pinned)`` node IDs, best first.

    Pinned are the nodes that the source names by a short attribute value, then the owner and the most connected
    nodes, which a source mentions in words too common to rank; BM25 orders the others that share a word with it.
    """
    source, nodes = _source(source_change), snapshot.nodes
    names = {key: {value.casefold().strip() for value in _strings(record)} for key, record in nodes.items()}
    holders = Counter(name for held in names.values() for name in held)
    exact = {}
    for key, held in names.items():
        found = [(holders[name], -len(name)) for name in held
                 if EXACT_LENGTHS[0] <= len(name) <= EXACT_LENGTHS[1] and holders[name] <= EXACT_SHARED
                 and name in source and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", source)]
        if found:
            exact[key] = min(found)
    documents = {key: _words("\n".join([record["summary"], *_strings(record)])) for key, record in nodes.items()}
    frequency = Counter(word for words in documents.values() for word in set(words))
    query = sorted(tokens(source) & frequency.keys(), key=lambda word: (frequency[word], word))[:QUERY_WORDS]
    weight = {word: math.log(1 + (len(nodes) - frequency[word] + 0.5) / (frequency[word] + 0.5)) for word in query}
    average = sum(map(len, documents.values())) / max(len(documents), 1)
    scores = {}
    for key, words in documents.items():
        shared = Counter(word for word in words if word in weight)
        if shared:
            norm = BM25_K1 * (1 - BM25_B + BM25_B * len(words) / average)
            scores[key] = sum(weight[word] * count * (BM25_K1 + 1) / (count + norm) for word, count in shared.items())
    degree = Counter(edge[end] for edge in snapshot.edges.values() for end in ("from_id", "to_id"))
    hubs = [getattr(snapshot, "personal_context_node", None),
            *sorted(degree, key=lambda key: (-degree[key], key))[:HUB_LIMIT]]
    pinned = sorted(exact, key=lambda key: (exact[key], -scores.get(key, 0), key))
    pinned = list(dict.fromkeys([*pinned, *(key for key in hubs if key in nodes)]))
    rest = sorted(scores.keys() - set(pinned), key=lambda key: (-scores[key], key))
    return pinned + rest, pinned


def card(snapshot, key):
    """A node cut to about ``CARD_BYTES``: the start of its summary and its shortest attribute values."""
    record, shown = snapshot.nodes[key], {}
    result = {"id": record["id"], "summary": record["summary"][:CARD_SUMMARY], "attributes": shown}
    truncated = len(record["summary"]) > CARD_SUMMARY
    values = [(name, value) for name, members in record["attributes"].items() for value in members]
    for name, value in sorted(values, key=lambda item: (len(str(item[1])), item[0], str(item[1]))):
        held = shown.get(name, [])
        shown[name] = [*held, value]
        if len(encode(result)) > CARD_BYTES:
            shown[name] = held
            if not held:
                del shown[name]
            truncated = True
            break
    return {"record": result, "truncated": truncated}


def candidates(snapshot, source_change, *, limit=CANDIDATE_LIMIT):
    ordered, pinned = rank(snapshot, source_change)
    cards = [card(snapshot, key) for key in ordered[:limit]]
    return cards, {"matched": len(ordered), "exact": len(pinned), "shown": len(cards)}


def note_sample(snapshot, source_change, selected, edge_ids, *, rng=None):
    """Notes that link a selected node or sampled edge or share a word with the source; at random when too many."""
    notes, words = getattr(snapshot, "notes", {}), tokens(_source(source_change))
    linked = {("node", key) for key in selected} | {("edge", key) for key in edge_ids}
    eligible = sorted(key for key, note in notes.items() if words & tokens(note["text"])
                      or any((link["kind"], link["id"]) in linked for link in note["objects"]))
    more = len(eligible) > NOTE_SAMPLE
    chosen = sorted((rng or random.SystemRandom()).sample(eligible, NOTE_SAMPLE)) if more else eligible
    return {"note_ids": chosen,
            "notes": [{"id": key, "text": notes[key]["text"][:NOTE_EXCERPT],
                       "text_truncated": len(notes[key]["text"]) > NOTE_EXCERPT,
                       "objects": notes[key]["objects"]} for key in chosen],
            "counts": {"eligible": len(eligible), "returned": len(chosen)}, "truncated": more,
            "notice": ("More eligible notes exist beyond this random sample. " if more else "")
            + "Use search_context with kind note or list_linked_notes to find others."}


def sample(snapshot, selected, *, rng=None):
    rng, chosen = rng or random.SystemRandom(), set(selected)
    x = sorted(chosen)
    ends = {key: {edge["from_id"], edge["to_id"]} for key, edge in snapshot.edges.items()}
    neighbors = sorted(set().union(*(pair for pair in ends.values() if pair & chosen)) - chosen)
    y = sorted(rng.sample(neighbors, min(40, len(neighbors))))
    chosen.update(y)
    eligible = sorted(key for key, pair in ends.items() if pair <= chosen)
    edges = sorted(rng.sample(eligible, min(60, len(eligible))))
    omitted = {"neighbors": len(neighbors) > len(y), "edges": len(eligible) > len(edges)}
    return {"revision": snapshot.revision, "X": x, "Y": y, "edge_ids": edges,
            "nodes": [snapshot.read("node", key) for key in x + y],
            "edges": [snapshot.read("edge", key) for key in edges],
            "counts": {"X": len(x), "eligible_neighbors": len(neighbors), "returned_neighbors": len(y),
                       "eligible_edges": len(eligible), "returned_edges": len(edges)},
            "truncated": omitted,
            "notice": ("More eligible context exists beyond this random sample. " if any(omitted.values()) else "")
            + INVITATION}


def _payload(source_change, cards, counts):
    counts = {**counts, "shown": len(cards)}
    if counts["matched"] > len(cards):
        notice = (f"These are the {len(cards)} best-matching of {counts['matched']} existing nodes that share words "
                  "with the source; the others were left out to bound this request. ")
    else:
        notice = "These are all the existing nodes that share words with the source. "
    return {"source_change": source_change, "candidates": cards, "candidate_counts": counts,
            "candidate_notice": notice + "Each candidate is a shortened card, not the whole record."}


def prepare(snapshot, source_change, runner, *, directory, max_payload_bytes=1024 * 1024, rng=None,
            on_identity=None, limit=CANDIDATE_LIMIT):
    cards, counts = candidates(snapshot, source_change, limit=limit)

    def size(shown):
        return len(encode({"instructions": INSTRUCTIONS, "payload": _payload(source_change, cards[:shown], counts)}))

    if size(len(cards)) > max_payload_bytes:
        ensure(size(0) <= max_payload_bytes, "Bootstrap source change exceeds the configured byte limit")
        cards = cards[:bisect_right(range(len(cards)), max_payload_bytes, key=size) - 1]
    payload, selected = _payload(source_change, cards, counts), []
    if cards:
        result = runner.run(stage="bootstrap", instructions=INSTRUCTIONS, payload=payload, directory=directory,
                            output_schema=SELECTION_SCHEMA, on_identity=on_identity)
        ensure(result.status == "completed", "Bootstrap model turn did not complete")
        with refuse((ValueError, TypeError), "Bootstrap did not return the required JSON selection"):
            selection = json.loads(result.output)
        validate(selection, SELECTION_SCHEMA, "bootstrap selection")
        selected = list(dict.fromkeys(selection["node_ids"]))
    supplied = [item["record"]["id"] for item in cards]
    ensure(set(selected) <= set(supplied), "Bootstrap selected an ID outside the supplied candidates")
    graph = sample(snapshot, selected, rng=rng)
    return {"candidate_ids": supplied, "candidate_counts": payload["candidate_counts"], "model_called": bool(cards),
            **graph, "notes": note_sample(snapshot, source_change, graph["X"], graph["edge_ids"], rng=rng)}
