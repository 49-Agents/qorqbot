from __future__ import annotations

import re

from .clients import CLAUDE, CODEX, NAMES

SUGGESTIONS = {CLAUDE: ("opus", "sonnet", "fable", "haiku"), CODEX: ("gpt-6-luna",)}
_FAMILIES = {CLAUDE: re.compile(r"claude|(opus|sonnet|fable|haiku|opusplan|best)(\[[0-9a-z]+\])?\Z"),
             CODEX: re.compile(r"gpt|codex|chatgpt|o[0-9]")}


def family(model) -> str | None:
    name = model.strip().lower() if isinstance(model, str) else ""
    return next((client for client, pattern in _FAMILIES.items() if pattern.match(name)), None)


def fits(client, model) -> bool:
    return family(model) in (None, client)


def mismatch_text(client, model, who=None) -> str:
    other = CODEX if client == CLAUDE else CLAUDE
    return (f"{str(model)[:60]} is a {NAMES[other]} model, and {who or 'this agent'} uses {NAMES[client]}. "
            f"Choose a {NAMES[client]} model, or leave it on default.")
