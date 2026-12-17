"""Error types shared by the pipeline and the backends."""


class UploadError(Exception):
    """Base class for all errors raised by the uploader."""


class UsageError(UploadError):
    """Invalid configuration or invocation (exit code 2)."""


class SelectionError(UsageError):
    """The selection rules cannot be satisfied (e.g. an explicitly listed file is missing)."""


class PreparationError(UploadError):
    """A local preparation step (conversion, packaging, hashing) failed (exit code 1)."""


class UnsupportedCapability(UsageError):
    """The configuration asks a backend for something it cannot do."""


class BackendError(UploadError):
    """A storage-backend failure that is not worth retrying."""


class TransientError(BackendError):
    """A storage-backend failure that is worth retrying (timeouts, 5xx, throttling)."""


class ConflictError(BackendError):
    """The destination object already exists and the write was create-only."""


class PermissionDenied(BackendError):
    """The credentials are not allowed to perform the operation."""


class ChecksumMismatch(BackendError):
    """The backend reported a checksum different from the local one."""


class FileChangedError(UploadError):
    """A local file changed between hashing and the end of its transfer."""
