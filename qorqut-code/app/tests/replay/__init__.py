"""Offline replay harness: a seeded fake instance, fake providers, scripted tool steps and checks.

The harness drives the real MCP presentation layer (``MCPTransport._single_result``: operation dispatch, ``finalize``
and ``mcp_presentation.serialize``) with the role's real tool permissions and the compact output the model sees, records
the trace, checks the five invariants over it and reports the metrics. Fake providers are test-package objects; no
production code is changed.

Entry points:
    python3 qorqut-code/app/tests/replay/run.py          # every scenario, one at a time, then the metrics table
    python3 qorqut-code/tools/run_tests.py --suite app -k replay   # the app suite shim
"""
