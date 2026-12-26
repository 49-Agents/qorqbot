"""Keyless local helper for the installation's existing trusted owner HTTP API."""
import argparse
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


def invoke(url, project, operation, arguments):
    base = url.rstrip('/')
    parts = urlsplit(base)
    if parts.scheme not in {'http', 'https'} or not parts.netloc or parts.path or parts.query or parts.fragment or parts.username:
        raise ValueError('URL must be a service origin, such as http://127.0.0.1:1049')
    path = '/api/project/' + quote(project, safe='') if project else '/api/root'
    request = Request(f'{base}{path}/operations/{operation}', data=json.dumps(arguments).encode(),
                      headers={'Content-Type': 'application/json', 'Origin': base}, method='POST')
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:1049')
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--project', help='Project slug')
    scope.add_argument('--global', dest='global_scope', action='store_true')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('recipients').add_argument('--role-id')
    send = commands.add_parser('send')
    send.add_argument('--to', dest='to_agent_id')
    send.add_argument('--reply-to')
    send.add_argument('--message-file', required=True, help='UTF-8 file, or - for stdin')
    send.add_argument('--idempotency-key', required=True, help='Reuse this key for retries of the same message')
    history = commands.add_parser('history')
    history.add_argument('--thread-id')
    history.add_argument('--counterpart-id', help='Current conversation counterpart agent ID')
    history.add_argument('--after', type=int, default=0)
    history.add_argument('--limit', type=int, default=20)
    args = parser.parse_args(argv)

    def given(*names):
        return {name: getattr(args, name) for name in names if getattr(args, name)}

    if args.command == 'send':
        if not args.to_agent_id and not args.reply_to:
            parser.error('send requires --to or --reply-to')
        message = (sys.stdin.read(16001) if args.message_file == '-'
                   else Path(args.message_file).read_text(encoding='utf-8'))
        operation = 'agents_message_send'
        body = {'message': message, 'idempotency_key': args.idempotency_key, **given('to_agent_id', 'reply_to')}
    elif args.command == 'history':
        operation = 'agents_messages_list'
        body = {'after': args.after, 'limit': args.limit, **given('thread_id', 'counterpart_id')}
    else:
        operation, body = 'agents_message_recipients', given('role_id')
    try:
        result = invoke(args.url, args.project, operation, body)
    except HTTPError as error:
        try:
            result = json.load(error)
        except ValueError:
            result = {'status': 'error', 'error': {'message': 'HTTP request failed', 'status': error.code}}
    except (ValueError, OSError):  # includes URLError and TimeoutError
        print(json.dumps({'status': 'error', 'error': {
            'message': 'Service request failed; use the same idempotency key when retrying'}}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('status') == 'ok' else 1


if __name__ == '__main__':
    raise SystemExit(main())
