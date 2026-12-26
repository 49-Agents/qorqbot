from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError

from qorqut.catalog.packages import content_hash
from .context import ContextSource

PREFERENCES_REF = "user-preferences/preferences"
PREFERENCES_ROOT = "user-preferences/SKILL.md"
_IDENTITY = {"ref": PREFERENCES_REF, "kind": "skill", "path": "SKILL.md", "root_path": PREFERENCES_ROOT}


def load_preferences(view):
    def read():
        try:
            found = view.layer.catalog.read_entry(PREFERENCES_REF)
            entry, body = found["entry"], found["body"]
            revision = entry["revision"]
            if (any(entry[key] != value for key, value in _IDENTITY.items())
                    or not all(isinstance(text, str) for text in (body, revision)) or not body.strip() or not revision):
                raise ValueError("invalid canonical preference entry")
            return ContextSource(PREFERENCES_REF, body, revision, content_hash(body.encode("utf-8")), PREFERENCES_ROOT,
                                 "agentic", preserve_text=True)
        except (AgenticError, KeyError, TypeError, ValueError) as exc:
            raise DomainError("invalid_user_preferences", "Canonical user preferences are missing or malformed; set up "
                              "user-preferences/preferences at user-preferences/SKILL.md") from exc
    return view.consistent(read)


def plugin_discovery_guidance(instructions):
    return instructions.render("plugin-discovery")
