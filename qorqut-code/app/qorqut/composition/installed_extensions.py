from .stores import store

OWNER = "installed-extensions"
TABLE = "extensions"
STATUSES = ("not_set_up", "setting_up", "ready", "needs_attention")
SCHEMA = ("""CREATE TABLE extensions (
    id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 32),
    status TEXT NOT NULL CHECK(status IN ('not_set_up','setting_up','ready','needs_attention')),
    note TEXT,
    switches_json TEXT NOT NULL CHECK(json_valid(switches_json) AND json_type(switches_json)='object'),
    in_effect_json TEXT NOT NULL CHECK(json_valid(in_effect_json) AND json_type(in_effect_json)='array'),
    source_digest TEXT,
    package_revision TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1)
)""",)

storage_contribution = store(OWNER, TABLE, ("id",), SCHEMA, revision_column="revision")
