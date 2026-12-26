from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID

from .agent_browsers import ACTIONS

BROWSER_OPERATION = "browser_turn"
AGENT_BROWSER_MANAGE = "agent_browser_manage"
WEBSITE_SIGN_IN = "website_sign_in"


# Said of the tool that acts on pages. A plain string, not a tool-instructions key: the wording ships with the rule.
PUBLIC_ACTS = (" A session publishes, posts, submits, books or launches in the owner's name only what it was given as its public act, "
               "and calls public_act_check right before that step.")


def _register(runtime, name, version, properties, description, refused_as=None):
    def unavailable(*_args, **_kwargs):
        raise RuntimeError(f"{refused_as or name} must be dispatched by the authenticated MCP bridge")

    runtime.registry.register(OperationDescriptor(name, {
        "type": "object", "additionalProperties": False, "properties": properties, "required": ["action"],
    }, version=version, effect_kind="records", supports_signoff=False, scope_kinds=frozenset({"global"}),
        exposure=frozenset({"mcp"}), global_capability="read_global_context",
        resolve_namespace=lambda _context, _arguments: "global", description=description,
        prepare=unavailable, apply=unavailable))


def _optional(kind, **limits):
    return {"type": [kind, "null"], **limits}


def register_browser_operation(runtime):
    def described(schema, key):
        return {**schema, "description": instruction_text("operations-" + key)}

    uuid, words = {"anyOf": [UUID, {"type": "null"}]}, {"type": "string", "maxLength": 2000}
    text, legacy = _optional("string", maxLength=2000), "legacy-callers-only-omit-when-using-handle"
    _register(runtime, BROWSER_OPERATION, 2, {
        "action": {"enum": ["acquire", "status", "command", "checkpoint", "renew", "release", "artifact", "reconcile", "list"]},
        "protocol": described({"enum": ["handles", "legacy"], "default": "legacy"},
                              "use-handles-on-acquire-for-compact-replies-and"),
        "turn_id": described(uuid, legacy),
        "lease_id": described(uuid, legacy),
        "turn_token": described(_optional("string", maxLength=128), legacy),
        "consumer_id": described(uuid, "optional-uuid-of-your-own-choosing-given-on"),
        "browser_id": described(_optional("string", pattern="^[a-z0-9][a-z0-9-]{0,62}$"),
                                "ordubashy-only-on-acquire-with-protocol-handles-the"),
        "browser_key": described(_optional("string", maxLength=200),
                                 "durable-workers-use-the-exact-assignment-target-native"),
        "handle": described(_optional("string", pattern="^b[a-f0-9]{12}$"),
                            "short-browser-handle-returned-by-acquire-use-it"),
        "action_id": described(_optional("string", minLength=1, maxLength=200),
                               "stable-action-identity-reused-exactly-for-reconciliation-defaults"),
        "command": _optional(
            "array", items=words, maxItems=32,
            description="One command, each word its own item. Commands: read, observe, snapshot, get, click, dblclick, "
                        "fill, type, press, hover, focus, check, uncheck, select, upload, drag, find, scroll, wait, "
                        "goto, go-back, go-forward, reload, tab-list, tab-new, tab-select, tab-close, frame, eval, "
                        "screenshot, pdf, console, resize, dialog-accept, dialog-dismiss, captcha, tab-reference, "
                        "download. read returns only text the page shows; read --all returns the text a page hides. "
                        "The browser skill gives their arguments."),
        "commands": _optional(
            "array", minItems=1, maxItems=10, items={"type": "array", "minItems": 1, "maxItems": 32, "items": words},
            description="Several commands in one call, 1 to 10, in place of command; give one of the two. Not for "
                        "a delegated assignment, which runs one command per call. They run in order and the run "
                        "stops at the first command that exits non-zero, times out or cannot start, or when the "
                        "request's time is nearly used up. Every command is checked first: if one is refused, none runs. "
                        "The reply has results (one entry per command that "
                        "ran: command, exit_code, stdout, stderr when not empty, truncated when stdout was cut) and, when "
                        "the run stopped, stopped (index, reason, message, not_run). A timeout is reported in stopped, not "
                        "raised: look at the page before repeating anything."),
        "checkpoint": _optional("object"), "last_action": text,
        "pending_outcome": _optional("object"), "next_action": text,
        "lease_seconds": _optional("integer", minimum=30, maximum=900),
        "reason": text, "artifact_handle": _optional("string", maxLength=1000),
        "offset": _optional("integer", minimum=0),
        "limit": _optional("integer", minimum=1, maximum=65536),
    }, instruction_text("operations-use-a-browser-over-trusted-mcp-native-callers") + PUBLIC_ACTS)
    return runtime


def register_agent_browser_management(runtime):
    _register(runtime, AGENT_BROWSER_MANAGE, 1, {"action": {"enum": list(ACTIONS)}},
              instruction_text("operations-set-up-diagnose-repair-restart-or-stop-an"))
    _register(runtime, WEBSITE_SIGN_IN, 1, {
        "action": {"enum": ["open", "status", "sign_out"]},
        "site": {"type": "string", "maxLength": 300, "description": "A website such as notion.so, or its https sign-in address. "
                                                                    "Required for open and sign_out."},
    }, "Connect the owner's account on a website through the agent browser (Ordubashy only). Use this when the owner "
       "asks to connect a site such as Notion, or when work needs their account there. Start here, not with browser_turn or "
       "another browser tool. First say in Chat exactly which "
       "website you are opening, then call open: the site's sign-in page opens in the Shared browser and nothing is paused. "
       "Use the returned tab reference in a browser-action Signoff when provided. Otherwise tell the owner to use the "
       "named Browser view. Wait for them to sign in, then check the account in Shared Chrome. "
       "Only if the owner cannot use the live view, ask for the "
       "password or code you do not have, type it yourself, and never repeat it or write it anywhere else. status lists "
       "connected sites; session_saved only means the site left cookies, and many sites do that before login, so open "
       "the site to confirm the owner is really signed in. sign_out removes one. Before sending or "
       "changing anything on a signed-in site, get the owner's approval in a Signoff. Nothing else enforces that.",
              refused_as=AGENT_BROWSER_MANAGE)
    return runtime
