import argparse
import json
import sqlite3

from qorqut_operations.contracts import DomainError

from qorqut.service.instance_arguments import add_instance_arguments


def command_parser(description):
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["inspect", "apply"])
    add_instance_arguments(parser)
    return parser


def answer(run):
    """Print the outcome of ``run()`` as one JSON line and return the exit status."""
    try:
        response = {"ok": True, "result": run()}
    except DomainError as error:
        response = {"ok": False, "error": error.to_dict()}
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        response = {"ok": False, "error": {"code": "invalid_request", "message": str(error)}}
    print(json.dumps(response))
    return 0 if response["ok"] else 1
