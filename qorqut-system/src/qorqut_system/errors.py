class LayerError(Exception):
    pass


class PrivateFileError(LayerError):
    pass


class UnsupportedSystem(LayerError):
    pass


class UnsafePath(LayerError):
    pass


class UnexpectedFileType(UnsafePath):
    def __init__(self, mode: int):
        super().__init__("Unexpected file type in an anchored read")
        self.mode = mode


class PathChanged(UnsafePath):
    pass


class PipeExchange(LayerError):
    """``reason`` is ``timeout``, ``bound``, ``ended``, ``acknowledgement`` or ``dirty``."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
