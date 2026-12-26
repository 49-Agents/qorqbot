#!/usr/bin/env python3
"""Lossless review pages and explicit coverage arguments for Overseer extraction.

    overseer_review.py assemble --out DIR RESPONSE.json [RESPONSE.json ...]
    overseer_review.py verify DIR
    overseer_review.py coverage DIR --run-id RUN [--reviewed REVIEWED.json] [--unresolved UNRESOLVED.json]
                                    [--next-cursor CURSOR] [--operation-prefix PREFIX]

Inputs are the exact JSON responses of the existing ``overseer_episode_get`` tool (or a full-source response with
``source_ref`` and ``content``), saved unedited as local files, in fetch order, each page inside the envelope
``{"request_cursor": <cursor sent, or null>, "response": <response>}``. Only a chain proven by those cursors, from a first
request without one to an explicit final ``next_cursor: null``, counts as fetch-complete; bare pages still assemble and verify
individual sources but leave their episode ``unverified``. The helper reads local files only: it holds no credentials and
calls no service.

``assemble`` groups the content fragments by exact source identity, requires contiguous offsets from zero, one coherent
reference per identity, ``json`` encoding, valid JSON and a SHA-256 equal to the reference's ``content_hash``, and writes the
complete text of every fully assembled source to numbered page files plus one ``manifest.json``. Pages only divide the text;
nothing is trimmed, filtered or summarized. Incomplete sources stay pending and inconsistent ones are rejected, both listed
in the manifest, never filled in. ``coverage`` turns an explicitly supplied list of exact reviewed references into
``overseer.coverage.record`` arguments. Nothing is ever inferred from a fetch: the list is the caller's attestation that
every rendered page of those sources was read.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from uuid import UUID

FORMAT = "overseer-review-manifest"
VERSION = 1
MAX_REFS = 200  # the coverage operation's limit per list
PAGE_CHARS = 40000
LINE_CHARS = 1000
MIN_PART = 200  # no smaller piece of a source is started at the end of a page
IDENTITY_FIELDS = ("provider", "kind", "namespace", "record_id", "revision", "content_hash")
HASH = re.compile(r"[0-9a-f]{64}\Z")
OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}\Z")
RECORD_KEYS = {"source_ref", "content_fragment", "encoding", "offset"}
PART_HEAD = re.compile(r"=== (S\d{4,}) part (\d+)/(\d+) chars (\d+)-(\d+) of (\d+) ===\Z")
PART_END = re.compile(r"=== end (S\d{4,}) part (\d+)/(\d+) sha256 ([0-9a-f]{64}) ===\Z")


class ReviewError(Exception):
    """Refuses the whole request; a problem of one source goes into the manifest instead."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(text, errors="strict"):
    return hashlib.sha256(text.encode("utf-8", errors)).hexdigest()


def input_digest(value):
    return digest(canonical(value), "surrogatepass")


def _pairs(items):
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError("duplicate JSON key: " + key)
        value[key] = item
    return value


def _constant(name):
    raise ValueError("non-finite JSON number: " + name)


def parse_documents(text, label="input"):
    decoder = json.JSONDecoder(object_pairs_hook=_pairs, parse_constant=_constant)
    text = text.lstrip("\ufeff")
    blank = re.compile(r"[ \t\r\n]*")
    documents, position = [], blank.match(text).end()
    while position < len(text):
        try:
            value, position = decoder.raw_decode(text, position)
        except ValueError as error:
            raise ReviewError(f"{label}: invalid JSON: {error}") from error
        documents.append(value)
        position = blank.match(text, position).end()
    if not documents:
        raise ReviewError(f"{label}: no JSON document")
    return documents


def _canonical_uuid(value, message):
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as error:
        raise ReviewError(message) from error


def source_identity(ref, *, strict_namespace=False):
    if not isinstance(ref, dict):
        raise ReviewError("a source reference must be an object")
    for field in ("provider", "kind", "record_id", "revision", "content_hash"):
        if not isinstance(ref.get(field), str) or not ref[field].strip():
            raise ReviewError(f"source_ref.{field} must be a nonempty string")
    if not HASH.match(ref["content_hash"]):
        raise ReviewError("source_ref.content_hash must be a SHA-256 hex digest")
    namespace = ref.get("namespace")
    if not isinstance(namespace, dict) or not {"kind", "project_id"} <= namespace.keys():
        raise ReviewError("source_ref.namespace must contain kind and project_id")
    kind, project = namespace["kind"], namespace["project_id"]
    if kind not in ("global", "project") or (kind == "global") != (project is None):
        raise ReviewError("source_ref.namespace is invalid")
    if kind == "project":
        if not isinstance(project, str) or not project.strip():
            raise ReviewError("source_ref.namespace.project_id must be a nonempty string")
        if strict_namespace:
            _canonical_uuid(project, "source_ref.namespace.project_id must be a canonical UUID")
    return canonical([ref["provider"], ref["kind"], {"kind": kind, "project_id": project}, ref["record_id"],
                      ref["revision"], ref["content_hash"]])


def identity_ref(ref):
    return dict(zip(IDENTITY_FIELDS, json.loads(source_identity(ref))))


class Item:
    """One saved response. ``has_cursor``: the request cursor was saved too (``cursor`` None: the first page)."""

    def __init__(self, label, response, *, has_cursor=False, cursor=None):
        self.label, self.response, self.has_cursor, self.cursor = label, response, has_cursor, cursor


def _items(value, label):
    if isinstance(value, list):
        if value and all(isinstance(block, dict) and block.get("type") == "text"
                         and isinstance(block.get("text"), str) for block in value):
            return [item for number, block in enumerate(value)
                    for document in parse_documents(block["text"], f"{label}[{number}]")
                    for item in _items(document, label)]
        return [item for number, entry in enumerate(value) for item in _items(entry, f"{label}[{number}]")]
    if not isinstance(value, dict):
        raise ReviewError(f"{label}: expected a tool response object")
    if "records" in value or {"source_ref", "content"} <= value.keys():
        return [Item(label, value)]
    if set(value) == {"request_cursor", "response"}:
        inner = _items(value["response"], label)
        cursor = value["request_cursor"]
        if len(inner) != 1 or cursor is not None and not isinstance(cursor, str):
            raise ReviewError(f"{label}: a request_cursor envelope wraps exactly one response")
        inner[0].has_cursor, inner[0].cursor = True, cursor
        return inner
    for key in ("result", "structuredContent", "content"):
        if key in value and len(value) <= 2:
            return _items(value[key], label)
    raise ReviewError(f"{label}: not an overseer_episode_get page or a full-source response")


def load_items(paths, stdin=None):
    items = []
    for path in paths:
        if path == "-":
            label, text = "stdin", (sys.stdin if stdin is None else stdin).read()
        else:
            label, text = str(path), _read(path)
        for number, document in enumerate(parse_documents(text, label), 1):
            items.extend(_items(document, label if number == 1 else f"{label}#{number}"))
    return items


def _page(item, index, errors):
    """One episode page with its valid records, or None; what is wrong is appended to ``errors``."""
    response, where = item.response, {"input": item.label}

    def bad(message, code="malformed_response"):
        errors.append({"code": code, "message": message, **where})

    episode, frontier = response.get("id"), response.get("frontier")
    if not isinstance(episode, str) or not episode:
        return bad("episode page lacks an id")
    where["episode"] = episode
    if not (isinstance(frontier, dict) and isinstance(frontier.get("snapshot_id"), str)
            and isinstance(frontier.get("captured_at"), str) and isinstance(frontier.get("providers"), list)):
        return bad("episode page lacks a frontier with snapshot_id, captured_at and providers")
    cursor = response.get("next_cursor")
    if "next_cursor" not in response or cursor is not None and (not isinstance(cursor, str) or not cursor):
        return bad("next_cursor must be present, either null (final page) or a nonempty string; "
                   "a missing one is not final")
    found, gaps = response.get("records"), response.get("gaps")
    if not (isinstance(found, list) and isinstance(gaps, list) and all(isinstance(gap, dict) for gap in gaps)):
        return bad("episode page lacks a records list or a gaps list of objects")
    if "cursor_reset" in response and type(response["cursor_reset"]) is not bool:
        return bad("cursor_reset must be a boolean")
    records = []
    for number, record in enumerate(found):
        if not isinstance(record, dict) or set(record) != RECORD_KEYS:
            bad(f"record {number} must contain exactly {sorted(RECORD_KEYS)}")
            continue
        if record["encoding"] != "json":
            bad(f"record {number} has unsupported encoding {record['encoding']!r}", "unsupported_encoding")
            continue
        offset, text, ref = record["offset"], record["content_fragment"], record["source_ref"]
        if type(offset) is not int or offset < 0 or not isinstance(text, str) or not text:
            bad(f"record {number} needs a nonnegative integer offset and a nonempty fragment")
            continue
        try:
            key = _material_identity(ref)
        except ReviewError as error:
            bad(f"record {number}: {error}")
            continue
        records.append((key, ref, offset, text))
    if "source_refs" in response and response["source_refs"] != [
            record.get("source_ref") if isinstance(record, dict) else None for record in found]:
        bad("source_refs disagree with the records")
    return {"index": index, "item": item, "id": episode, "cursor": cursor,
            "reset": response.get("cursor_reset") is True, "frontier": frontier, "records": records, "gaps": gaps,
            "related": response.get("related_episodes") or [], "digest": input_digest(response)}


def _material_identity(ref):
    key = source_identity(ref)
    if ref.get("material_ref") is None:
        raise ReviewError("source_ref.material_ref is required")
    return key


def _distinct(values):
    return [value for _, value in sorted({canonical(value): value for value in values}.items())]


def _chain(episode, pages, errors):
    """(episode summary, the pages that count) of the pages supplied for one episode; None stands for a bad page."""
    broken = None in pages
    chain, superseded = [], []

    def error(code, item, message):
        errors.append({"code": code, "episode": episode, "input": item.label, "message": message})

    for page in filter(None, pages):
        if page["reset"] and chain:
            superseded += chain
            chain = []
        if chain and chain[-1]["cursor"] is None:
            error("page_after_final", page["item"], "a different page follows the page with a null next_cursor")
        chain.append(page)
    linked = bool(chain) and all(page["item"].has_cursor for page in chain)
    for before, after in zip(chain, chain[1:]):
        item = after["item"]
        if item.has_cursor and before["item"].has_cursor and item.cursor != before["cursor"]:
            linked = False
            error("cursor_chain_broken", item,
                  "the request cursor is not the previous page's next_cursor; a page was skipped")
    if linked and chain[0]["item"].cursor is not None and not chain[0]["reset"]:
        linked = False
        error("cursor_chain_broken", chain[0]["item"],
              "the first supplied page was not requested without a cursor; earlier pages are missing")
    last = chain[-1]["cursor"] if chain else None
    # Complete needs proof: every request cursor saved and matching, from a first page to an explicit null.
    if broken or any(entry.get("episode") == episode for entry in errors):
        state = "broken"
    elif not chain or last is not None:
        state = "unfinished"
    else:
        state = "complete" if linked else "unverified"
    related = [link for page in chain for link in page["related"] if isinstance(link, dict)]
    captured = sum(1 for link in related if link.get("captured") is True)
    return {"id": episode, "pages": [page["index"] for page in chain],
            "superseded_pages": [page["index"] for page in superseded],
            "finished": bool(chain) and last is None and not broken, "chain": state, "next_cursor": last,
            "cursor_linkage": "verified" if linked else "unverified", "related_captured": captured,
            "related_uncaptured": len(related) - captured}, chain


def assemble(items, *, page_chars=PAGE_CHARS, line_chars=LINE_CHARS):
    """(manifest, page texts). A source that is incomplete or inconsistent is listed, never repaired."""
    if type(page_chars) is not int or type(line_chars) is not int or page_chars < 1 or line_chars < 1:
        raise ReviewError("page_chars and line_chars must be positive integers")
    errors, inputs, pages_of, whole, sources = [], [], {}, [], {}
    frontier, frontier_gaps = None, []
    for index, item in enumerate(items):
        response = item.response
        entry = {"index": index, "input": item.label, "sha256": input_digest(response)}
        inputs.append(entry)
        if "records" not in response:  # a full-source response
            whole.append((index, item))
            continue
        page = _page(item, index, errors)
        if page is None:
            if isinstance(response.get("id"), str):
                pages_of.setdefault(response["id"], []).append(None)
            continue
        entry["episode"] = page["id"]
        if frontier is None:
            frontier = {key: page["frontier"][key] for key in ("snapshot_id", "captured_at", "providers")}
            frontier_gaps = page["frontier"].get("gaps") or []
        elif any(page["frontier"][key] != frontier[key] for key in ("snapshot_id", "captured_at")):
            raise ReviewError(f"{item.label}: responses span more than one frontier snapshot; "
                              "assemble each frontier separately")
        pages = pages_of.setdefault(page["id"], [])
        if any(other and other["digest"] == page["digest"] for other in pages):
            entry["duplicate"] = True
        else:
            pages.append(page)

    def source(key, ref):
        if key not in sources:
            sources[key] = {"key": key, "ref": ref, "pieces": [], "finished": {}, "episodes": [], "problems": [],
                            "pending": []}
        return sources[key]

    def fragment(chain, finished, key, ref, offset, text, label, episode=None):
        record = source(key, ref)
        if canonical(record["ref"]) != canonical(ref):
            record["problems"].append(("incoherent_ref", "fragments of one identity carry different references "
                                       "(material_ref, provenance or locator disagree)", label))
            return
        record["pieces"].append((chain, offset, text, label))
        record["finished"][chain] = finished
        if episode is not None and episode not in record["episodes"]:
            record["episodes"].append(episode)

    episodes, gaps = [], []
    for episode, pages in pages_of.items():
        summary, chain = _chain(episode, pages, errors)
        episodes.append(summary)
        for page in chain:
            gaps += page["gaps"]
            for key, ref, offset, text in page["records"]:
                fragment(episode, summary["finished"], key, ref, offset, text, page["item"].label, episode)
    for index, item in whole:
        response = item.response
        try:
            ref = response["source_ref"]
            key = _material_identity(ref)
            if response.get("availability", "available") != "available":
                source(key, ref)["pending"].append("source_unavailable")
                continue
            fragment(f"source:{index}", True, key, ref, 0, canonical(response["content"]), item.label)
        except (ReviewError, KeyError, ValueError) as error:
            errors.append({"code": "malformed_response", "input": item.label,
                           "message": f"full-source response: {error}"})

    texts, listed = {}, []
    for number, record in enumerate(sources.values(), 1):
        sid = "S%04d" % number
        status, text = _reassemble(record, errors, sid)
        if status == "assembled":
            texts[sid] = text
        rejected = [message for _, message, _ in record["problems"]] if status == "rejected" else []
        listed.append({"id": sid, "key": record["key"], "ref": record["ref"], "status": status,
                       "length": len(text) if status == "assembled" else None,
                       "content_hash": record["ref"]["content_hash"], "episodes": record["episodes"],
                       "reasons": record["pending"] + rejected})
    batch = digest(canonical([entry["sha256"] for entry in inputs]))
    pages, layout = _render(listed, texts, batch, page_chars, line_chars)
    for entry in listed:
        entry["pages"] = [page["number"] for page in layout
                          if any(part["source"] == entry["id"] for part in page["parts"])]
    counts = {status: sum(entry["status"] == status for entry in listed)
              for status in ("assembled", "pending", "rejected")}
    chains = {state: sum(episode["chain"] == state for episode in episodes)
              for state in ("complete", "unverified", "unfinished", "broken")}
    complete = (chains["complete"] == len(episodes) and not errors and not counts["pending"]
                and not counts["rejected"])
    manifest = {"format": FORMAT, "version": VERSION, "batch_id": batch, "page_chars": page_chars,
                "line_chars": line_chars, "frontier": frontier,
                "inventory_gaps": _distinct(gap for gap in frontier_gaps if isinstance(gap, dict)),
                "inputs": inputs, "episodes": episodes, "pages": layout, "sources": listed, "gaps": _distinct(gaps),
                "errors": errors,
                "summary": {"fetch_complete": complete, "sources": len(listed), **counts, "pages": len(pages),
                            "chains": chains}}
    return manifest, pages


def _reassemble(record, errors, sid):
    """(status, text) of one source; its rejections are also appended to ``errors``."""
    problems, pending = record["problems"], record["pending"]
    if pending and not record["pieces"] and not problems:
        return "pending", ""
    by_chain = {}
    for chain, offset, text, label in record["pieces"]:
        by_chain.setdefault(chain, []).append((offset, text, label))
    pieces = []
    for found in by_chain.values():
        start, previous = None, ""
        for offset, text, label in sorted(found, key=lambda piece: piece[:2]):
            if offset == start:
                if text != previous:
                    problems.append(("conflicting_fragment", f"two different fragments at offset {offset}", label))
            elif start is not None and offset < start + len(previous):
                problems.append(("overlapping_fragments", f"fragments overlap at offset {offset}", label))
            else:
                pieces.append((offset, text))
                start, previous = offset, text
    joined = ""
    if not problems:
        # Pieces of different chains may overlap as long as they agree.
        for offset, text in sorted(pieces):
            if offset > len(joined):
                problems.append(("missing_fragment", f"no fragment covers characters {len(joined)}-{offset}", ""))
                break
            shared = joined[offset:offset + len(text)]
            if not text.startswith(shared):
                problems.append(("conflicting_fragment",
                                 f"fragments from different pages disagree near offset {offset}", ""))
                break
            joined += text[len(shared):]
    if not problems:
        matches = False
        try:
            matches = digest(joined) == record["ref"]["content_hash"]
        except UnicodeEncodeError:
            problems.append(("not_utf8_encodable", "the reassembled text cannot be encoded as UTF-8", ""))
        if matches:
            try:
                json.loads(joined, object_pairs_hook=_pairs, parse_constant=_constant)
            except ValueError as error:
                problems.append(("invalid_json", f"the reassembled text is not valid JSON: {error}", ""))
        elif not problems:
            if record["finished"] and not any(record["finished"].values()):
                pending.append(f"awaiting continuation: {len(joined)} characters received so far")
                return "pending", ""
            problems.append(("content_hash_mismatch", f"the {len(joined)} reassembled characters do not match "
                             "content_hash (trailing fragments missing or content altered)", ""))
    if problems:
        for code, message, label in problems:
            errors.append({"code": code, "message": message, "source": sid, **({"input": label} if label else {})})
        return "rejected", ""
    return ("pending", "") if pending else ("assembled", joined)


def page_name(number):
    return "page-%04d.txt" % number


def _wrap(text, width):
    """Lines of at most ``width`` characters that join back exactly, breaking after a space in the last 2/5."""
    lines, position = [], 0
    while position < len(text):
        end = min(position + width, len(text))
        if end < len(text):
            space = text.rfind(" ", position + width * 3 // 5, end)
            end = space + 1 if space != -1 else end
        lines.append(text[position:end])
        position = end
    return lines


def _end_marker(number, total):
    following = f"next: {page_name(number + 1)} ===" if number < total else "last page ==="
    return f"=== END OF PAGE {number}/{total} {following}"


def _layout(sized, page_chars):
    """Pages as lists of (source id, start, end); a source that fits on one page is not split."""
    pages, used = [[]], 0
    for sid, size in sized:
        if used and size <= page_chars < used + size:
            pages.append([])
            used = 0
        start = 0
        while start < size:
            if used and page_chars - used < min(MIN_PART, size - start):
                pages.append([])
                used = 0
            take = min(page_chars - used, size - start)
            pages[-1].append((sid, start, start + take))
            used += take
            start += take
    return [page for page in pages if page]


def _render(sources, texts, batch, page_chars, line_chars):
    layout = _layout([(sid, len(text)) for sid, text in texts.items()], page_chars)
    totals, seen = {}, {}
    for parts in layout:
        for sid, _, _ in parts:
            totals[sid] = totals.get(sid, 0) + 1
    refs = {entry["id"]: entry["ref"] for entry in sources}
    pages, described = [], []
    for number, parts in enumerate(layout, 1):
        lines = [f"OVERSEER REVIEW PAGE {number}/{len(layout)}  batch {batch}",
                 'Lines starting with "| " are the exact source text (canonical JSON). Join the lines of one part with '
                 "no separator: wrapping is for display only. Nothing is cut, filtered or summarized. Attest a source "
                 "only after reading all of its parts."]
        entries = []
        for sid, start, end in parts:
            part = seen[sid] = seen.get(sid, 0) + 1
            total, ref, piece = totals[sid], refs[sid], texts[sid][start:end]
            lines += [f"=== {sid} part {part}/{total} chars {start}-{end} of {len(texts[sid])} ===",
                      f"provider={ref['provider']} kind={ref['kind']} record_id={ref['record_id']} "
                      f"revision={ref['revision']} namespace={canonical(ref['namespace'])} "
                      f"content_hash={ref['content_hash']}",
                      *("| " + line for line in _wrap(piece, line_chars)),
                      f"=== end {sid} part {part}/{total} sha256 {digest(piece)} ==="]
            entries.append({"source": sid, "part": part, "parts": total, "start": start, "end": end})
        text = "\n".join([*lines, _end_marker(number, len(layout))]) + "\n"
        pages.append(text)
        described.append({"number": number, "file": page_name(number), "sha256": digest(text), "parts": entries})
    return pages, described


def parse_page(text):
    """[(source id, part, parts, start, end, total, content, declared slice sha256)] of one page."""
    parts, head, content = [], None, []
    for line in text.split("\n"):
        if found := PART_HEAD.match(line):
            head, content = (found[1], *map(int, found.groups()[1:])), []
            continue
        found = PART_END.match(line)
        if found and head and found[1] == head[0]:
            parts.append((*head, "".join(content), found[4]))
            head = None
        elif head is not None and line.startswith("| "):
            content.append(line[2:])
    return parts


def verify_pages(manifest, pages):
    problems, found = [], {}
    described_pages = manifest["pages"]
    if len(pages) != len(described_pages):
        problems.append(f"expected {len(described_pages)} pages, found {len(pages)}")
    for described, text in zip(described_pages, pages):
        name = described["file"]
        if digest(text) != described["sha256"]:
            problems.append(f"{name} differs from the manifest")
        if not text.endswith(_end_marker(described["number"], len(described_pages)) + "\n"):
            problems.append(f"{name} lacks its end marker")
        for sid, part, _, start, end, total, content, declared in parse_page(text):
            if digest(content) != declared or len(content) != end - start:
                problems.append(f"{name}: part {part} of {sid} is damaged")
            found.setdefault(sid, []).append((start, content, total))
    for entry in manifest["sources"]:
        sid = entry["id"]
        pieces = sorted(found.pop(sid, []))
        if entry["status"] != "assembled":
            if pieces:
                problems.append(f"{sid} is {entry['status']} but has page content")
            continue
        text = "".join(piece[1] for piece in pieces)
        contiguous = pieces and pieces[0][0] == 0 and all(
            a[0] + len(a[1]) == b[0] for a, b in zip(pieces, pieces[1:]))
        if not contiguous or len(text) != entry["length"] or digest(text) != entry["content_hash"]:
            problems.append(f"{sid} cannot be reconstructed exactly from the pages")
    return problems + [f"{sid} appears on pages but not in the manifest" for sid in found]


def reconstruct(manifest, pages):
    parts = {}
    for text in pages:
        for sid, _, _, start, _, _, content, _ in parse_page(text):
            parts.setdefault(sid, []).append((start, content))
    return {sid: "".join(content for _, content in sorted(found)) for sid, found in parts.items()}


def write_batch(manifest, pages, out, *, replace=False):
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        if not replace:
            raise ReviewError(f"{out} is not empty; use --replace to rewrite a previous batch")
        for old in [*out.glob("page-*.txt"), out / "manifest.json"]:
            old.unlink(missing_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    files = [(described["file"], text) for described, text in zip(manifest["pages"], pages)]
    files.append(("manifest.json", json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"))
    for name, text in files:
        (out / name).write_text(text, encoding="utf-8", newline="\n")


def load_batch(directory):
    directory = Path(directory)
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        pages = [(directory / page["file"]).read_text(encoding="utf-8") for page in manifest["pages"]]
    except (OSError, ValueError, KeyError) as error:
        raise ReviewError(f"{directory}: cannot read the batch: {error}") from error
    if manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
        raise ReviewError(f"{directory}: not an {FORMAT} version {VERSION}")
    return manifest, pages


def validate_coverage_record(record):
    fields = {"schema_version", "run_id", "frontier", "analyzed_sources", "pending_sources", "gaps", "complete",
              "next_cursor"}
    if set(record) != fields or record["schema_version"] != 1 or type(record["schema_version"]) is not int:
        raise ReviewError("coverage record has the wrong fields")
    run_id, frontier, cursor = record["run_id"], record["frontier"], record["next_cursor"]
    if not (isinstance(run_id, str) and run_id.strip() and isinstance(frontier, dict)
            and {"snapshot_id", "captured_at", "providers"} <= frontier.keys()
            and isinstance(frontier["captured_at"], str) and isinstance(frontier["providers"], list)
            and all(isinstance(entry, dict) and {"provider", "anchor"} <= entry.keys()
                    and isinstance(entry["provider"], str) and entry["provider"].strip()
                    for entry in frontier["providers"])):
        raise ReviewError("coverage record needs a run_id and a frontier with snapshot_id, captured_at and providers")
    _canonical_uuid(frontier["snapshot_id"], "frontier.snapshot_id must be a canonical UUID")
    keys = []
    for field in ("analyzed_sources", "pending_sources"):
        refs = record[field]
        if not isinstance(refs, list) or len(refs) > MAX_REFS:
            raise ReviewError(f"{field} must be a list of at most {MAX_REFS} references")
        found = [source_identity(ref, strict_namespace=True) for ref in refs]
        if len(set(found)) != len(found):
            raise ReviewError(f"{field} repeats an exact source reference")
        keys.append(set(found))
    if keys[0] & keys[1]:
        raise ReviewError("pending_sources overlaps analyzed_sources")
    if not isinstance(record["gaps"], list) or type(record["complete"]) is not bool:
        raise ReviewError("gaps must be a list and complete a boolean")
    if cursor is not None and (not isinstance(cursor, str) or not cursor.strip()):
        raise ReviewError("next_cursor must be null or a nonempty string")
    if record["complete"] and (record["pending_sources"] or record["gaps"] or cursor is not None):
        raise ReviewError("complete requires no pending sources, gaps or continuation")


def _requested(manifest, refs, what):
    by_key = {source["key"]: source for source in manifest["sources"]}
    found, problems = {}, []
    for number, ref in enumerate(refs):
        where = f"{what}[{number}]"
        try:
            key = source_identity(ref)
        except ReviewError as error:
            problems.append(f"{where}: {error}")
            continue
        source = by_key.get(key)
        if source is None:
            problems.append(f"{where}: {ref.get('record_id')} revision {ref.get('revision')} is not in this batch "
                            "(stale or mismatched reference)")
        elif any(name not in IDENTITY_FIELDS and source["ref"].get(name) != value for name, value in ref.items()):
            problems.append(f"{where}: {source['id']} differs from the batch's reference (stale or mismatched)")
        else:
            found[key] = source
    if problems:
        raise ReviewError("; ".join(problems))
    return list(found.values())


def build_coverage(manifest, run_id, *, reviewed=(), unresolved=(), next_cursor=None,
                   operation_prefix="overseer-coverage"):
    """``overseer.coverage.record`` requests; only ``reviewed``, the caller's attestation, counts as analyzed."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ReviewError("an admitted extraction run_id is required")
    if manifest.get("frontier") is None:
        raise ReviewError("the batch has no frontier: coverage needs at least one episode page")
    if not OPERATION_ID.match(operation_prefix + ":0") or operation_prefix.lower().startswith("run:"):
        raise ReviewError("operation prefix must be a valid operation ID start and not use the reserved run: namespace")
    chosen = _requested(manifest, list(reviewed), "reviewed_sources")
    unfit = [f"{source['id']} is {source['status']}" for source in chosen if source["status"] != "assembled"]
    if unfit:
        raise ReviewError("sources without complete verified content cannot be marked reviewed: " + ", ".join(unfit))
    present = {source["key"]: source for source in manifest["sources"]}
    reasons, absent = [], {}
    for number, entry in enumerate(unresolved):
        where = f"unresolved[{number}]"
        if not (isinstance(entry, dict) and set(entry) == {"source_ref", "reason"}
                and isinstance(entry["reason"], str) and entry["reason"].strip() and len(entry["reason"]) <= 2000):
            raise ReviewError(f"{where} needs a source_ref and a reason of 1-2000 characters")
        ref = entry["source_ref"]
        try:
            key = source_identity(ref, strict_namespace=True)
        except ReviewError as error:
            raise ReviewError(f"{where}: {error}") from error
        if key in present:
            _requested(manifest, [ref], where)
        elif absent.setdefault(key, ref) != ref:
            raise ReviewError(f"{where}: the same source is declared twice with different reference metadata")
        reasons.append((key, identity_ref(ref), entry["reason"]))
    analyzed = {source["key"] for source in chosen}
    clash = [present[key]["id"] for key, _, _ in reasons if key in analyzed]
    if clash:
        raise ReviewError("sources cannot be both reviewed and unresolved: " + ", ".join(clash))
    gaps = _distinct([*manifest["gaps"], *({"code": "unresolved_source", "source": identity, "reason": reason}
                                           for _, identity, reason in reasons)])
    done = [present[key]["ref"] for key in sorted(present) if key in analyzed]
    # Sources the batch could not deliver are declared unread beside the ones nobody attested.
    waiting = {**{key: source["ref"] for key, source in present.items() if key not in analyzed}, **absent}
    pending = [waiting[key] for key in sorted(waiting)]
    errors = manifest["errors"]
    whole = (not errors and not pending and not gaps and next_cursor is None and bool(done)
             and all(episode["chain"] == "complete" for episode in manifest["episodes"]))
    count = max(-(-len(done) // MAX_REFS), -(-len(pending) // MAX_REFS), 1)
    requests = []
    for index in range(count):
        span, last = slice(index * MAX_REFS, (index + 1) * MAX_REFS), index == count - 1
        record = {"schema_version": 1, "run_id": run_id, "frontier": manifest["frontier"],
                  "analyzed_sources": done[span], "pending_sources": pending[span],
                  "gaps": [] if index else gaps, "complete": whole and last,
                  "next_cursor": next_cursor if last else None}
        validate_coverage_record(record)
        operation_id = f"{operation_prefix}:{digest(canonical(record))[:40]}"
        requests.append({"operation": "overseer.coverage.record",
                         "arguments": {"record": record, "operation_id": operation_id}})
    return {"requests": requests, "summary": {
        "batch_id": manifest["batch_id"], "requests": count, "analyzed_sources": len(done),
        "pending_sources": len(pending), "gaps": len(gaps), "unresolved_not_in_batch": len(absent),
        "chains": manifest["summary"]["chains"], "fetch_complete": manifest["summary"]["fetch_complete"],
        "batch_complete": whole, "errors": len(errors),
        "note": "analyzed_sources is only what the reviewed list attests; this does not finish the workflow, and "
                "complete describes this batch only"}}


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ReviewError(f"{path}: cannot read: {error}") from error


def _listed(path, key):
    """The JSON list of a file, bare or under ``key``; [] without a file."""
    if not path:
        return []
    value = parse_documents(_read(path), str(path))[0]
    value = value.get(key) if isinstance(value, dict) else value
    if not isinstance(value, list):
        raise ReviewError(f"expected a JSON list (or an object with {key})")
    return value


def main(argv=None, stdin=None, stdout=None):
    out = stdout or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("assemble")
    build.add_argument("--out", required=True)
    build.add_argument("--page-chars", type=int, default=PAGE_CHARS)
    build.add_argument("--line-chars", type=int, default=LINE_CHARS)
    build.add_argument("--replace", action="store_true")
    build.add_argument("responses", nargs="+")
    commands.add_parser("verify").add_argument("batch")
    cover = commands.add_parser("coverage")
    cover.add_argument("batch")
    cover.add_argument("--run-id", required=True)
    for option in ("--reviewed", "--unresolved", "--next-cursor"):
        cover.add_argument(option)
    cover.add_argument("--operation-prefix", default="overseer-coverage")
    args = parser.parse_args(argv)

    def show(value, **options):
        print(json.dumps(value, indent=2, **options), file=out)

    try:
        if args.command == "assemble":
            manifest, pages = assemble(load_items(args.responses, stdin), page_chars=args.page_chars,
                                       line_chars=args.line_chars)
            problems = verify_pages(manifest, pages)
            if problems:
                raise ReviewError("internal rendering check failed: " + "; ".join(problems))
            write_batch(manifest, pages, args.out, replace=args.replace)
            show({"out": args.out, "read_every_page": [page["file"] for page in manifest["pages"]],
                  "summary": manifest["summary"], "errors": manifest["errors"],
                  "pending": [{"source": source["id"], "reasons": source["reasons"]}
                              for source in manifest["sources"] if source["status"] == "pending"],
                  "episodes_not_proven_complete": [{"id": episode["id"], "chain": episode["chain"]}
                                                   for episode in manifest["episodes"]
                                                   if episode["chain"] != "complete"]}, ensure_ascii=False)
            return 1 if manifest["errors"] else 0
        manifest, pages = load_batch(args.batch)
        problems = verify_pages(manifest, pages)
        if args.command == "verify":
            show({"ok": not problems, "problems": problems})
            return 1 if problems else 0
        if problems:
            raise ReviewError("the batch on disk no longer matches its manifest: " + "; ".join(problems))
        reviewed = _listed(args.reviewed, "reviewed_sources")
        unresolved = _listed(args.unresolved, "unresolved")
        show(build_coverage(manifest, args.run_id, reviewed=reviewed, unresolved=unresolved,
                            next_cursor=args.next_cursor, operation_prefix=args.operation_prefix), ensure_ascii=False)
        return 0
    except ReviewError as error:
        print(f"overseer_review: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
