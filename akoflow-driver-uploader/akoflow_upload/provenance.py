"""Execution context: which workflow, version, run and activity produced the data.

AkôFlow already records, for every activity attempt, an *artifact manifest* with the
SHA-256 of each file the activity created (``internal/provider/artifact_observer.go``).
The upload manifest is written into the activity workspace, so the daemon observes and
checksums it like any other output: that is the link between this manifest and the
run in AkôFlow's own provenance records, whatever the runtime.

Inside the container the identifiers come from (first match wins):

1. explicit ``provenance.*`` configuration;
2. ``AKOFLOW_*`` environment variables (the Kubernetes runtime injects
   ``AKOFLOW_RUN_ID`` and ``AKOFLOW_ACTIVITY_ID``; the local Docker runtime currently
   does not – see docs/akoflow-core-integration.md);
3. otherwise the value is ``null`` and its source is recorded as ``unavailable``.
"""
from __future__ import annotations

import dataclasses
import os
import platform
import secrets
import sys
from datetime import datetime, timezone
from typing import Optional

from . import TOOL_NAME, __version__

ENV_KEYS = {
    "workflow_id": ("AKOFLOW_WORKFLOW_ID",),
    "workflow_version": ("AKOFLOW_WORKFLOW_VERSION_ID", "AKOFLOW_WORKFLOW_VERSION"),
    "run_id": ("AKOFLOW_RUN_ID",),
    "activity_id": ("AKOFLOW_ACTIVITY_ID",),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclasses.dataclass
class ExecutionContext:
    workflow_id: Optional[str]
    workflow_version: Optional[str]
    run_id: Optional[str]
    activity_id: Optional[str]
    sources: dict
    upload_id: str
    started_at: datetime
    observation_root: Optional[str] = None

    def template_vars(self) -> dict:
        return {"workflow_id": self.workflow_id, "workflow_version": self.workflow_version,
                "run_id": self.run_id, "activity_id": self.activity_id, "upload_id": self.upload_id,
                "date": self.started_at.strftime("%Y-%m-%d")}

    def as_manifest(self) -> dict:
        return {
            "workflow_id": self.workflow_id, "workflow_version": self.workflow_version,
            "run_id": self.run_id, "activity_id": self.activity_id,
            "identifier_sources": self.sources,
            "observation_root": self.observation_root,
            "link": ("the daemon's artifact manifest for this activity attempt records the SHA-256 "
                     "of this manifest file"),
        }


def build_context(config_provenance: dict, env: dict) -> ExecutionContext:
    values, sources = {}, {}
    for key, env_names in ENV_KEYS.items():
        configured = config_provenance.get(key)
        if configured:
            values[key], sources[key] = str(configured), "config"
            continue
        for name in env_names:
            if env.get(name):
                values[key], sources[key] = env[name], f"env:{name}"
                break
        else:
            values[key], sources[key] = None, "unavailable"
    started = utc_now()
    upload_id = started.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    return ExecutionContext(started_at=started, upload_id=upload_id, sources=sources,
                            observation_root=env.get("AKOFLOW_OBSERVATION_ROOT"), **values)


def software() -> dict:
    info = {"tool": TOOL_NAME, "version": __version__, "python": sys.version.split()[0],
            "platform": platform.platform(terse=True)}
    for module in ("boto3", "botocore", "google.cloud.storage", "pyarrow", "zstandard", "yaml"):
        try:
            mod = __import__(module, fromlist=["__version__"])
            info[module] = getattr(mod, "__version__", "unknown")
        except ImportError:
            continue
    image = os.environ.get("AKOFLOW_UPLOADER_IMAGE")
    if image:
        info["image"] = image
    return info
