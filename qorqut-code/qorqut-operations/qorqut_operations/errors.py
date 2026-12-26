def _contracts():
    # Imported late: short-lived processes load this module and must not pay for the contracts.
    from qorqut_operations import contracts
    return contracts


class DomainError(Exception):
    def __init__(self, code, message, *, retryable=False, field_errors=None, current_revision=None, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.current_revision = current_revision
        self.field_errors, self.details = (
            None if value is None else _contracts().freeze(value) for value in (field_errors, details))

    def to_dict(self):
        optional = {"field_errors": self.field_errors, "current_revision": self.current_revision, "details": self.details}
        return {"code": self.code, "message": self.message, "retryable": self.retryable,
                **{key: _contracts().plain(value) for key, value in optional.items() if value is not None}}


class NotInEffect(DomainError):
    """Can pass without a change of records or rules, for example when an extension is back."""


def require(valid, message, code="validation_error", **more):
    if not valid:
        raise DomainError(code, message, **more)
