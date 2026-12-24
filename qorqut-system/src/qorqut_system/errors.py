"""The errors the system layer raises.

Feature code translates these into its own error type, so callers keep the type they saw before the move.
"""


class LayerError(Exception):
    """A system operation could not be done, for a reason the message explains."""


class PrivateFileError(LayerError):
    """A private folder or file does not meet its rules."""


class UnsupportedSystem(LayerError):
    """The operation is not available on this system in this version of the layer."""


class UnsafePath(LayerError):
    """A path cannot be used for this operation without risking another file."""


class UnexpectedFileType(UnsafePath):
    """An anchored read found a symbolic link or a non-regular file."""

    def __init__(self, mode: int):
        super().__init__("Unexpected file type in an anchored read")
        self.mode = mode


class PathChanged(UnsafePath):
    """The path stopped being the object an operation created while the operation was securing it."""


class PipeExchange(LayerError):
    """A bounded conversation with a program over its pipes could not be done.

    ``reason`` says which way it failed, so the caller answers in its own words: ``timeout`` (the time ran out),
    ``bound`` (a stream passed its byte bound), ``ended`` (the program ended before the line the caller waited for),
    ``acknowledgement`` (the line was not the one expected) or ``dirty`` (the program ended with a non-zero code or
    left output the caller never read).
    """

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
