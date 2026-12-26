from importlib import import_module

# Loaded on first use: short-lived processes import ``storage.safe_io`` alone and must not pay for the rest.
_EXPORTS = {name: module for module, names in {
    "admission": ("InstallationRecoveryLock", "RecoveryAdmission"),
    "assembly": ("Assembly", "AssemblyBuilder", "AssemblyError", "FileEffectContribution", "RecordEffectContribution",
                 "SchemaTarget", "StorageContribution", "TransactionContribution"),
    "database": ("Database", "DatabaseIdentity", "UnitOfWork"),
    "directories": ("RegisteredDirectoryTarget", "observe_directory"),
    "directory_layout": ("DIRECTORY_ACTION", "directory_values", "layout_hash"),
    "files": ("FileApplier", "RegisteredFileTarget", "file_values"),
    "locks": ("LockPaths",),
    "quiescence": ("BoundedWriter", "KnownZeroWriters", "QuiescenceProof", "RecoveryBarrierProof", "RecoveryQuiescer",
                   "UnprovenStop", "void_stop"),
    "receipts": ("ApplyReceipts", "IdempotencyReceipts"),
    "recovery_gate": ("DatabaseMaintenanceGate", "GateClosure"),
    "repositories": ("Repository",),
    "specs": ("TableSpec",),
}.items() for name in names}
__all__ = sorted(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    attribute = "ACTION" if name == "DIRECTORY_ACTION" else name
    value = globals()[name] = getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), attribute)
    return value


def __dir__():
    return sorted({*globals(), *_EXPORTS})
