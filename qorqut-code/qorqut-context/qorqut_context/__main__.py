from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .engine import Context
from .input_modes import collection_page, page, text_page
from .pipeline import Pipeline, PropagationError
from .runner import EFFORTS, SERVICE_TIERS, RunnerConfig, limit_names
from .schema import GRAPH_KINDS, RECORD_KINDS, ContextError, ensure, refuse


class ForbiddenRunner:
    def __init__(self, config):
        self.config = config

    def run(self, **kwargs):
        raise ContextError("A deterministic command must never call a model")


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        raise ContextError(message)


def _argument(*names, **options):
    return names, options


def parser():
    result = JsonParser(description="Local Qorqut source-to-graph context")
    result.add_argument("--repo", required=True, help="Explicit shared context repository (never the engine repository)")
    result.add_argument("--runtime", help="Separate runtime; default is <repo>.runtime")
    commands = result.add_subparsers(dest="command", required=True)

    def command(name, summary, *arguments):
        # Even a help of None would put a command into the list of commands.
        added = commands.add_parser(name, **({"help": summary} if summary else {}))
        for names, options in arguments:
            added.add_argument(*names, **options)
        return added

    def page(limit=20):
        return (_argument("--offset", type=int, default=0), _argument("--limit", type=int, default=limit), revision)

    revision = _argument("--revision", help="Published historical revision; default is current")
    submitted_by, event = _argument("--submitted-by", required=True), _argument("event_id")
    operation = _argument("operation", choices=("add", "edit", "remove"))
    audit = _argument("--audit", action="store_true")
    graph_kind, record_kinds = _argument("kind", choices=GRAPH_KINDS), (*RECORD_KINDS, "source")
    model = (
        _argument("--model", default=RunnerConfig.model),
        _argument("--effort", default=RunnerConfig.effort, choices=EFFORTS),
        _argument("--service-tier", default=RunnerConfig.service_tier, choices=SERVICE_TIERS),
        _argument("--codex", default=RunnerConfig.executable, help="Installed Codex executable"),
        *(_argument("--" + name.replace("_", "-"), type=float if name.endswith("timeout") else int,
                    default=getattr(RunnerConfig, name)) for name in limit_names()))

    command("init", "Initialize shared context with its canonical owner person node",
            _argument("--basic-entity-type", action="append", default=[]))
    command("submit", "Submit and propagate one source change", operation,
            _argument("path", help="Managed foundation/... .md or .txt path"),
            _argument("--input-file", help="Host-side source file for add/edit; bytes remain unchanged"), submitted_by,
            *(_argument("--" + name) for name in ("kind", "title", "origin", "origin-ref", "created-at")),
            _argument("--event-id", help="Reuse a submission's stable ID; input digest must match"), *model)
    command("submit-action", "Ingest one controlled-caller accepted action revision", operation,
            _argument("action_ref", help="Opaque upstream reference; never a path"), _argument("--revision-ref"),
            _argument("--input-file", help="Exact accepted UTF-8 text for add/edit"),
            _argument("--related-objects", type=json.loads, help="JSON list of kind/id/optional explanation pointers"),
            _argument("--tags", type=json.loads, help="JSON list of immutable revision snapshots: id, name, project_id (nullable); defaults to []"),
            submitted_by, _argument("--event-id"), _argument("--expected-previous-commit"), *model)
    command("retry", "Explicitly retry one saved event; recover ready/published work first", event, *model)
    command("notes", "List current notes, or those linking one current or historical node/edge",
            _argument("--object-kind", choices=GRAPH_KINDS), _argument("--object-id"), *page())
    for name, summary in (
            ("preview-supervised", "Validate and describe a supervised edit against the published head; changes nothing"),
            ("submit-supervised", "Apply the supervised edit files you name with its supporting document; never calls a model")):
        command(name, summary,
                _argument("--plan-file", required=True, help="Explicit qorqut-supervised-edit-v1 JSON plan"),
                _argument("--document-file", required=True,
                          help="Explicit supporting Markdown document; its bytes are preserved"),
                submitted_by, _argument("--event-id", required=True),
                _argument("--record-context", type=json.loads,
                          help="Optional JSON {scope, provenance} trusted-caller evidence"),
                _argument("--source-bytes", type=int, default=RunnerConfig.source_bytes))
    command("question-output", "Read the deliverable question output of a published event", event)
    command("ack-question-output", "Remove the delivered question payload of a published event", event,
            _argument("published_commit"))
    command("pending", "Inspect the durable pending event and latest attempt")
    command("recover", "Finish existing publication/indexing without model execution")
    command("discard", "Explicitly discard one unpublished draft", event)
    command("search", "Search a pinned published graph/source view", _argument("query", nargs="?", default=""),
            _argument("--kind", choices=record_kinds),
            _argument("--attributes", type=json.loads, help="JSON object of exact list-member filters"), *page()[1:])
    command("show-object", None, _argument("kind", choices=RECORD_KINDS), _argument("id"), revision)
    command("history", None, _argument("id"), _argument("--kind", choices=record_kinds, required=True), *page())
    source = command("source", "Inspect source-event evidence or a current source by ID")
    selection = source.add_mutually_exclusive_group(required=True)
    selection.add_argument("--commit")
    selection.add_argument("--id")
    for names, options in (_argument("--version", choices=("before", "after"), default="after"), *page(16000)):
        source.add_argument(*names, **options)
    command("handoff-notes", "List committed handoff dispositions; never sends anything",
            _argument("--include-empty", action="store_true"), *page())
    command("handoff-note", "Read one committed note by context event ID", event, *page(16000))
    command("action", "Look up an accepted action; --audit includes all revisions", _argument("action_ref"), audit,
            *page())
    command("actions-history", "List published Actions independently of graph subjects",
            _argument("--tag-id", help="Filter by the revision's tag ID"),
            _argument("--global-only", action="store_true", help="Only revisions without linked project tags"), audit,
            *page())
    command("action-timeline", "Read current or audit associations for a current/historical object", graph_kind,
            _argument("id"), audit, *page())
    return result


def _read_file(path, limit):
    """At most one byte more than ``limit``, which is enough to refuse the file."""
    with Path(path).open("rb") as handle:
        return handle.read(limit + 1)


def _announce(event_id):
    print(json.dumps({"event_id": event_id}), file=sys.stderr, flush=True)


def _submit(context, args):
    config = RunnerConfig(executable=args.codex, **{name: getattr(args, name) for name in (
        "model", "effort", "service_tier", *limit_names())})
    pipeline = Pipeline(context, config=config, on_event=_announce)
    if args.command == "retry":
        return pipeline.retry(args.event_id)
    ensure((args.operation == "remove") != bool(args.input_file),
           "Add/edit requires --input-file; removal must not supply it")
    content = _read_file(args.input_file, config.source_bytes) if args.input_file else None
    submission = {"submitted_by": args.submitted_by, "event_id": args.event_id}
    if args.command == "submit-action":
        with refuse(UnicodeDecodeError, "Accepted action text must be UTF-8"):
            text = None if content is None else content.decode()
        return pipeline.submit_action(args.operation, args.action_ref, text=text, revision_ref=args.revision_ref,
                                      related_objects=args.related_objects, tags=args.tags,
                                      expected_previous_commit=args.expected_previous_commit, **submission)
    metadata = {name: getattr(args, name) for name in ("kind", "title", "origin", "origin_ref", "created_at")
                if getattr(args, name) is not None}
    ensure(args.operation != "add" or {"kind", "title", "origin"} <= set(metadata),
           "Source additions require --kind, --title and --origin")
    return pipeline.submit(args.operation, args.path, content=content, metadata=metadata or None, **submission)


def _supervised(context, args):
    config = RunnerConfig(source_bytes=args.source_bytes)
    pipeline = Pipeline(context, runner=ForbiddenRunner(config), config=config, on_event=_announce)
    plan = _read_file(args.plan_file, 4 * config.source_bytes)
    ensure(len(plan) <= 4 * config.source_bytes, "The plan file exceeds the configured byte limit")
    document = _read_file(args.document_file, config.source_bytes)
    run = pipeline.preview_supervised if args.command == "preview-supervised" else pipeline.submit_supervised
    return run(json.loads(plan), content=document, submitted_by=args.submitted_by, event_id=args.event_id,
               record_context=args.record_context)


def execute(args):
    name = args.command
    ensure(args.runtime is not None or name not in (
        "preview-supervised", "submit-supervised", "question-output", "ack-question-output"),
           f"{name} requires an explicit --runtime; no default runtime is assumed")
    if name == "init":
        context = Context.initialize(args.repo, args.runtime, basic_entity_types=args.basic_entity_type)
        return {"status": "initialized", "revision": context.git.head(), "repository": str(context.root),
                "runtime": str(context.runtime)}
    context = Context(args.repo, args.runtime)
    if name in ("submit", "submit-action", "retry"):
        return _submit(context, args)
    if name in ("preview-supervised", "submit-supervised"):
        return _supervised(context, args)
    if name == "question-output":
        return context.question_output(args.event_id)
    if name == "ack-question-output":
        return context.acknowledge_question_output(args.event_id, args.published_commit)
    if name == "discard":
        return Pipeline(context).discard(args.event_id)
    if name in ("pending", "recover"):
        return getattr(Pipeline(context), name)()
    if name == "search":
        return {"items": [asdict(hit) for hit in context.search(
            args.query, revision=args.revision, kind=args.kind, attributes=args.attributes, limit=args.limit)]}
    snapshot = context.snapshot(args.revision)
    if name == "show-object":
        return snapshot.read(args.kind, args.id)
    window = {"offset": args.offset, "limit": args.limit}
    if name == "notes":
        ensure((args.object_kind is None) == (args.object_id is None),
               "--object-kind and --object-id must be given together")
        if args.object_kind:
            return snapshot.linked_notes(args.object_kind, args.object_id, **window)
        return {"revision": snapshot.revision,
                **collection_page([snapshot.read("note", key) for key in sorted(snapshot.notes)], **window)}
    if name == "handoff-notes":
        return snapshot.handoff_notes(include_empty=args.include_empty, **window)
    if name == "handoff-note":
        return snapshot.handoff_note(args.event_id, **window)
    if name == "action":
        return snapshot.action(args.action_ref, audit=args.audit, **window)
    if name == "actions-history":
        return snapshot.actions_history(tag_id=args.tag_id, global_only=args.global_only, audit=args.audit, **window)
    if name == "action-timeline":
        return snapshot.action_timeline(args.kind, args.id, audit=args.audit, **window)
    maximum = 100 if name == "history" else 64000
    ensure(args.offset >= 0 and 1 <= args.limit <= maximum,
           f"offset must be nonnegative and limit between 1 and {maximum}")
    if name == "history":
        return {"revision": snapshot.revision, **page(snapshot.history(args.id, kind=args.kind), **window)}
    if args.commit:
        evidence = snapshot.source_change(args.commit)
        return {"revision": snapshot.revision, "commit": args.commit, "event": evidence["event"],
                "version": args.version, **text_page(evidence[args.version], **window)}
    event = snapshot.sources.get(args.id)
    ensure(event and event["operation"] != "remove", "No current source with this ID; use its historical commit")
    return {"revision": snapshot.revision, "source": event["source"], "input_mode": event["input_mode"],
            **text_page(snapshot.files[event["source"]["path"]], **window)}


def main(argv=None):
    try:
        answer = {"ok": True, "result": execute(parser().parse_args(argv))}
    except PropagationError as error:
        answer = {"ok": False, "error": error.as_dict()}
    except (ContextError, OSError, ValueError) as error:
        answer = {"ok": False, "error": {"type": type(error).__name__, "reason": str(error)}}
    print(json.dumps(answer, ensure_ascii=False))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
