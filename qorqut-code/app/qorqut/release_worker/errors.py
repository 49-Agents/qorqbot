from contextlib import contextmanager


class ReleaseError(RuntimeError):
    """Shown to operators and recorded: names paths, identifiers and remedies, never command output."""


class UnsupportedAdapter(ReleaseError):
    pass


class ReconciliationRequired(ReleaseError):
    pass


class UncertainRemoteEffect(ReleaseError):
    """The transport failed, so the destination operation may still be running."""


def refuse(condition, message, error=ReleaseError):
    if condition:
        raise error(message)


def refuse_component(component, condition, problem, error=ReleaseError):
    """Reads the id only to refuse, so that a component without one still passes."""
    if condition:
        raise error(f"{component['id']}: {problem}")


@contextmanager
def explained(prefix, *others):
    """Turn a ReleaseError, or one of the other types, into a ReleaseError that says what it was for."""
    try:
        yield
    except (ReleaseError, *others) as exc:
        raise ReleaseError(f"{prefix}: {exc}") from exc
