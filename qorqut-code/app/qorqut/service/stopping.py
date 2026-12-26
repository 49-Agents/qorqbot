"""Stop adapters: they return a proof only on a service's own positive evidence, never on truthiness."""

from __future__ import annotations

from collections.abc import Callable

from qorqut_operations.storage.quiescence import QuiescenceProof, UnprovenStop

__all__ = ["capture_service", "context_loop", "drained", "history_observer", "void"]


def drained(name: str) -> QuiescenceProof:
    return QuiescenceProof(name, "drained")


def _adapter(call, proven, problem):
    def stop(name, service, timeout):
        report = call(service, timeout)
        if not proven(report):
            raise UnprovenStop(f"{name}: {problem(report)}")
        return drained(name)
    return stop


def _reporting(call, what, proven):
    return _adapter(call, proven, lambda report: f"the {what} did not report a completed stop ({report!r})")


def _settled(report):
    return isinstance(report, dict) and report.get("stopped") is True and report.get("in_flight") is False


def void(call: Callable[[object, float], object]) -> Callable[[str, object, float], QuiescenceProof]:
    return _adapter(call, lambda result: result is None,
                    lambda result: f"stop returned {type(result).__name__}, not the documented void stop evidence")


def context_loop(call: Callable[[object, float], object]) -> Callable[[str, object, float], QuiescenceProof]:
    return _reporting(call, "loop", _settled)


def capture_service(call: Callable[[object, float], object]) -> Callable[[str, object, float], QuiescenceProof]:
    return _reporting(call, "capture service", _settled)


def history_observer(call: Callable[[object, float], object]) -> Callable[[str, object, float], QuiescenceProof]:
    return _reporting(call, "observer", lambda report: getattr(report, "stopped", None) is True
                      and getattr(report, "snapshot_running", True) is False)
