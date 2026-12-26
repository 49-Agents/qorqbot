"""qorqut-agentic: a standalone agentic layer (authored skills, tools, workflows).

Importing this package has no side effects.
"""

from importlib import import_module

from .errors import ERROR_CODES, AgenticError

__version__ = "0.2.0"
__all__ = ["AgenticLayer", "AgenticError", "ERROR_CODES", "Selection", "LocalProcessRuntime",
           "ToolRuntime", "ExecutionRequest", "ExecutionResult", "__version__"]

# The layer and the runtimes bring schema and YAML libraries with them. A hook that runs for every input needs only
# ``behavior.instructions``, so these are imported when first asked for.
_LAZY = {"AgenticLayer": "layer", "Selection": "catalog", "ExecutionRequest": "runtime", "ExecutionResult": "runtime",
         "LocalProcessRuntime": "runtime", "ToolRuntime": "runtime"}


def __getattr__(name):
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = globals()[name] = getattr(import_module("." + _LAZY[name], __name__), name)
    return value
