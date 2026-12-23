"""AkôFlow scientific data upload and publishing activity.

One activity, several storage backends (local folder, S3-compatible, Google Cloud
Storage, Dataverse).  The pipeline is the same for every backend:

    selection -> values/serialization -> conversion -> packaging -> hashing
        -> transfer -> verification -> provenance manifest

Backends only implement what is genuinely backend-specific (authentication,
object creation, multipart/resumable transfer, server-side checksums).
"""

__version__ = "0.1.0"
TOOL_NAME = "akoflow-uploader"
