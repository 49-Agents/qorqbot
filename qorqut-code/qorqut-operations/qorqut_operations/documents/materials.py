MATERIAL_TYPES = ("conversation", "document", "excerpt", "post", "note", "mixed", "content")
RAW_KINDS = {"context_upload", "context_dump"}
DEFAULT_TYPES = {**dict.fromkeys(("context_note", "context", "pillar"), "document"), **dict.fromkeys(RAW_KINDS, "mixed"),
                 "content": "content", "email_message": "conversation"}
TAG = {"type": "string", "minLength": 1, "maxLength": 100, "pattern": r"\S"}
TAGS = {"type": "array", "items": TAG, "maxItems": 50, "uniqueItems": True}
FILTERS = {"material_type": {"enum": [*MATERIAL_TYPES]}, "origin": {"type": "string", "maxLength": 100}, "tag": TAG}


def classification(row, resource="documents"):
    """Empty for a record that is no material: one of an agent, or neither of a project nor Global."""
    kind = row.get("kind")
    shared = row.get("project_id") or row.get("namespace") == "global"
    if resource != "documents" or kind not in DEFAULT_TYPES or row.get("owning_agent_id") or not shared:
        return {}
    metadata, origin = row.get("metadata_json", {}), "email" if kind == "email_message" else "authored"
    if kind in RAW_KINDS or any(source.get("resource_type") == "documents" for source in row.get("source_refs_json", [])):
        origin = "upload"
    return {"material_type": metadata.get("material_type", DEFAULT_TYPES[kind]), "origin": metadata.get("origin", origin),
            "tags": [*metadata.get("tags", [])]}


def matches(value, args):
    return (all(name not in args or value.get(name) == args[name] for name in ("material_type", "origin"))
            and ("tag" not in args or args["tag"] in value.get("tags", [])))
