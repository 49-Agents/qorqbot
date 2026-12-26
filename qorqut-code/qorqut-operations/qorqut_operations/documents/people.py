"""What is known of a person. An affiliation gives no rights."""

from qorqut_operations.application.plans import schema
from qorqut_operations.errors import require
from qorqut_operations.team_channel import installation_owner_id

CONTACT = schema({name: {"type": "string", "maxLength": limit} for name, limit in (("email", 320), ("phone", 100), ("notes", 4000))})
AFFILIATION = {"enum": ["internal", "external"]}


def details(row, uow, *, project_id=None):
    """``row`` is a person document, or the principal of a human whose details are kept in ``project_id``."""
    metadata, affiliation = row.get("metadata_json", {}), "external"
    if row.get("kind") == "human":
        stored = uow.repository("project_person_details", project_id=project_id).get(row["id"])
        if stored:
            metadata = stored.get("details_json", {})
        if installation_owner_id(uow) == row["id"]:
            affiliation = "internal"
    summary = metadata.get("summary", "")
    if metadata.get("summary_owner") in (None, "filer"):
        summary = summary or metadata.get("filer_summary", "")
    contact = {"email": metadata.get("email", ""), "phone": metadata.get("phone", ""), "notes": "", **metadata.get("contact", {})}
    return {"affiliation": metadata.get("affiliation", affiliation), "contact": contact, "summary": summary}


def validate_changes(changes):
    email = changes.get("contact", {}).get("email", "")
    require(not email or email.count("@") == 1 and all(email.split("@")) and not any(map(str.isspace, email)),
            "Enter an email address or leave it empty")


def affiliation_effect(builder, resource):
    """Whichever operation writes an affiliation, the policy of this one decides."""
    builder.policy_effect(resource, "context_people_affiliation_set", "Set person internal/external affiliation")
