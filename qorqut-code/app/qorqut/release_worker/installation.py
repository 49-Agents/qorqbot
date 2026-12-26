from importlib.resources import files
import json

from .errors import ReleaseError, refuse


def validate_config(config):
    from jsonschema import Draft202012Validator
    schema = json.loads(files("qorqut.release_worker").joinpath("installation.schema.json").read_text())
    invalid = sorted((list(error.path) for error in Draft202012Validator(schema).iter_errors(config)), key=str)
    refuse(invalid, "Invalid installation field: " + ".".join(map(str, invalid[0] if invalid else ())))
    from qorqut.bootstrap.client import service_url
    from qorqut.extensions import validate_entries
    from qorqut_operations.contracts import DomainError
    try:
        # Structure only: each package validates its own settings when the host starts it.
        validate_entries(config.get("extensions"))
    except DomainError as exc:
        raise ReleaseError("Invalid extensions installation selection") from exc
    service_url(config["origin"])
    return config
