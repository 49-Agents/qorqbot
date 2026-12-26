"""Operator commands: validate the private configuration, enroll a producer, post a notification, read owner status.

    python -m qorqut_telegram validate --config PATH
    python -m qorqut_telegram example
    python -m qorqut_telegram enroll --producer-id ID --secret-file PATH
    python -m qorqut_telegram notify --socket PATH --secret-file PATH --payload-file FILE|-
    python -m qorqut_telegram notify --socket PATH --secret-file PATH --event-key K --title T --reason R [--text-file -]
    python -m qorqut_telegram status --url http://127.0.0.1:1071
    python -m qorqut_telegram resolve --url URL --outbox-id ID --expected-revision N --action retry|mark_delivered [--provider-message-id N]
    python -m qorqut_telegram composer-check --client codex|claude --screen FILE [--cursor X,Y] [--pasted-file FILE]

Nothing here prints a token, a producer secret or a chat/agent identifier. ``validate`` reads the token file only to check its
shape and never echoes it. No command writes the live configuration.
"""

import argparse
import hashlib
import json
from pathlib import Path
import secrets
import sys

from qorqut.private_files import write_private_file
from qorqut_operations.contracts import DomainError, new_id
from .client import GatewayError, notify
from .config import load_config, read_token, redacted_example

SERVICE = "http://127.0.0.1:1071"
PAYLOAD_FIELDS = ("event_key", "title", "text", "reason", "link")


def _show(value, status=0):
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
    return status


def _complain(message, status=2):
    print(message, file=sys.stderr)
    return status


def _validate(args):
    summary = None
    try:
        config = load_config(args.config, require_complete=True)
        summary, problems = config.redacted(), []
        if config.enabled:
            read_token(config)
    except DomainError as exc:
        problems = [exc.message]
    return _show({"valid": not problems, "problems": problems, "configuration": summary}, int(bool(problems)))


def _example(args):
    return _show(redacted_example())


def _enroll(args):
    path = Path(args.secret_file)
    if not path.is_absolute():
        return _complain("--secret-file must be an absolute path")
    secret = secrets.token_urlsafe(32)
    try:
        write_private_file(path.parent, path.name, f"{secret}\n".encode())
    except (DomainError, OSError) as exc:
        return _complain(f"Cannot create the secret file: {getattr(exc, 'message', type(exc).__name__)}", 1)
    return _show({"producer_id": args.producer_id, "secret_sha256": hashlib.sha256(secret.encode()).hexdigest(),
                  "note": "Add this object to program_gateway.producers in the private configuration; the secret stays in its file."})


def _input(name, limit):
    """At most ``limit`` characters from stdin (``-``), or a whole file."""
    return sys.stdin.read(limit) if name == "-" else Path(name).read_text(encoding="utf-8")


def _payload(args):
    if args.payload_file is None:
        if not (args.event_key and args.title and args.reason):
            raise ValueError("Give --payload-file, or --event-key, --title and --reason")
        return {**{name: getattr(args, name) for name in ("event_key", "title", "reason", "link", "state")},
                "text": _input(args.text_file, 4000)}
    if args.event_key or args.title or args.reason or args.link or (args.state, args.text_file) != ("firing", "-"):
        raise ValueError("--payload-file carries every field; do not combine it with the individual flags")
    payload = json.loads(_input(args.payload_file, 65536))
    if not isinstance(payload, dict) or set(payload) - {*PAYLOAD_FIELDS, "state"}:
        raise ValueError("The payload must be a JSON object with event_key, title, text, reason and optional link and state")
    return payload


def _notify(args):
    try:
        payload = _payload(args)
    except (ValueError, OSError) as exc:
        return _complain(f"Invalid notification payload: {type(exc).__name__ if isinstance(exc, OSError) else exc}")
    fields = {"state": "firing", **dict.fromkeys(PAYLOAD_FIELDS), **payload}
    if isinstance(fields["text"], str):
        fields["text"] = fields["text"].strip()
    try:
        return _show({"ok": True, "result": notify(args.socket, args.secret_file, **fields)})
    except GatewayError as exc:
        return _show({"ok": False, "error": {"code": exc.code, "message": str(exc), "retryable": exc.retryable}}, 1)
    except (DomainError, OSError) as exc:
        message = getattr(exc, "message", "Cannot read the secret file")
        return _show({"ok": False, "error": {"code": "invalid_configuration", "message": message}}, 2)


def _owner(args, operation, body):
    from urllib.error import HTTPError
    from urllib.parse import urlsplit
    from urllib.request import Request, urlopen
    try:
        origin = args.url.rstrip("/")
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path or parts.query or parts.fragment or parts.username:
            raise ValueError("URL must be a service origin")
        request = Request(f"{origin}/api/root/extensions/telegram/{operation}", data=json.dumps(body).encode(), method="POST",
                          headers={"Content-Type": "application/json", "Origin": origin})
        with urlopen(request, timeout=30) as response:
            answer = json.load(response)
    except HTTPError as exc:
        try:
            answer = json.load(exc)
        except ValueError:
            answer = {"status": "error", "error": {"message": "HTTP request failed", "status": exc.code}}
    except (ValueError, OSError):
        return _show({"status": "error", "error": {"message": "Service request failed"}}, 1)
    return _show(answer, int(answer.get("status") != "ok"))


def _status(args):
    return _owner(args, "telegram_status", {})


def _resolve(args):
    body = {"outbox_id": args.outbox_id, "action": args.action, "expected_revision": args.expected_revision,
            "idempotency_key": args.idempotency_key or new_id()}
    if args.provider_message_id is not None:
        body["provider_message_id"] = args.provider_message_id
    return _owner(args, "telegram_delivery_resolve", body)


def _composer_check(args):
    """Judges a saved ``tmux capture-pane -p -e`` screen."""
    from qorqut.transport import terminal_composer
    cursor = expect = None
    try:
        screen = Path(args.screen).read_text(encoding="utf-8", errors="replace")
        if args.cursor:
            x, y = map(int, args.cursor.split(","))
            cursor = x, y, True
    except (OSError, ValueError):
        return _complain("Cannot read the screen file or the cursor position (use X,Y)")
    if args.pasted_file:
        try:
            expect = Path(args.pasted_file).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return _complain("Cannot read the pasted-text file")
    reading = terminal_composer.read(args.client, screen, cursor, expect=expect)
    ready = reading.ready if expect is None else reading.state == "pasted"
    return _show({"client": args.client, "state": reading.state, "reason": reading.reason, "ready": ready}, int(not ready))


def _parser():
    parser = argparse.ArgumentParser(prog="python -m qorqut_telegram", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, handler, *required):
        added = commands.add_parser(name)
        added.set_defaults(handler=handler)
        for option in required:
            added.add_argument(option, required=True)
        return added.add_argument
    command("validate", _validate, "--config")
    command("example", _example)
    command("enroll", _enroll, "--producer-id", "--secret-file")
    option = command("notify", _notify, "--socket", "--secret-file")
    option("--payload-file", help="JSON object with event_key, title, text, reason, optional link and state; - for stdin")
    option("--event-key")
    option("--title")
    option("--text-file", default="-", help="UTF-8 file, or - for stdin")
    option("--reason")
    option("--link")
    option("--state", choices=("firing", "resolved"), default="firing")
    command("status", _status)("--url", default=SERVICE)
    option = command("resolve", _resolve)
    option("--url", default=SERVICE)
    option("--outbox-id", required=True, help="the exact outbox_id of the uncertain send or edit from status")
    option("--action", required=True, choices=("mark_delivered", "retry"))
    option("--expected-revision", type=int, required=True, help="the receipt_revision from status or delivery_get")
    option("--provider-message-id", type=int)
    option("--idempotency-key")
    option = command("composer-check", _composer_check)
    option("--client", required=True, choices=("codex", "claude"))
    option("--screen", required=True)
    option("--cursor", help="visible tmux cursor as X,Y (0-based); omit when the client hides its cursor")
    option("--pasted-file", help="the exact text that was pasted: classify a capture taken after the paste, "
           "and report ready only if that text (or the client's placeholder for it) occupies the composer")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
