"""Dataverse through its Native API, using only the Python standard library.

Ported from akoflow-driver-dataverse-uploader 0.2.0 (directory structure via
``directoryLabel``, tabular ingest off by default, checksum comparison, duplicate
handling, no duplicate datasets on retries) but without pyDataverse/httpx, whose timeout
behaviour that driver had to patch.

* Files keep their relative path: ``a/b/x.csv`` becomes ``x.csv`` in folder ``a/b``.
* The checksum Dataverse computes (MD5 by default; SHA-1/SHA-256/SHA-512 depending on
  ``:FileFixityChecksumAlgorithm``) is compared with the local file.
* Dataverse refuses a second file with identical content in a dataset; that case is
  recorded as ``deduplicated`` and points at the existing file.
* A dataset created by the uploader is remembered in the state directory, so a retried
  activity reuses it instead of creating another one.
* Nothing is replaced: Dataverse "replace" creates a new file version and is left to
  curators. Publishing is opt-in (``publish: true``) and only happens when every file
  was stored and verified.
* Uploads go through the standard ``/add`` endpoint, so the installation's
  ``:MaxFileUploadSizeInBytes`` applies; direct-to-S3 upload is not implemented.
* Object URIs point at one file: its PID (``doi:…``) when Dataverse assigned one, else
  ``<base_url>/api/access/datafile/<id>``.
* Opt-in (``reuse_released_files: true``): before uploading, the Search API is asked for a
  file with the same checksum in a *released* dataset version; an accepted hit is not
  uploaded again and is recorded as reused. Tested only against tests/mock_dataverse.py.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Optional

from ..errors import BackendError, ConflictError, PermissionDenied, TransientError, UsageError
from ..integrity import normalize
from .base import Backend, Capabilities, PutRequest, RemoteObject, clean_base_url

ALGORITHMS = {"MD5": "md5", "SHA-1": "sha1", "SHA-256": "sha256", "SHA-512": "sha512"}
DIRECTORY_LABEL_RE = re.compile(r"^[\w\-. /\\]*$", re.UNICODE)
LOCK_HINTS = ("lock", "Lock")
RELEASED_FILE = "released-file"  # RemoteObject.source of a reused file from a released dataset
NOT_RELEASED_STATUSES = {"draft", "unpublished", "deaccessioned", "in review"}


class _MultipartBody:
    """Streams multipart/form-data without loading the file into memory."""

    def __init__(self, fields: dict, file_field: str, filename: str, path: str, content_type: str):
        self.boundary = "akoflow-" + uuid.uuid4().hex
        pieces = []
        for name, value in fields.items():
            pieces.append((f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n"
                           f"Content-Type: application/json; charset=utf-8\r\n\r\n{value}\r\n").encode("utf-8"))
        quoted = filename.replace("\\", "\\\\").replace('"', '\\"')
        head = (f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                f"filename=\"{quoted}\"\r\nContent-Type: {content_type}\r\n\r\n").encode("utf-8")
        self.prefix = b"".join(pieces) + head
        self.suffix = f"\r\n--{self.boundary}--\r\n".encode("ascii")
        self.path = path
        self.length = len(self.prefix) + os.path.getsize(path) + len(self.suffix)
        self._stage = 0
        self._file = None

    @property
    def content_type(self) -> str:
        return f"multipart/form-data; boundary={self.boundary}"

    def read(self, size: int = -1) -> bytes:
        size = size if size and size > 0 else 1024 * 1024
        out = b""
        while len(out) < size and self._stage < 3:
            if self._stage == 0:
                out += self.prefix
                self._stage = 1
                self._file = open(self.path, "rb")
            elif self._stage == 1:
                chunk = self._file.read(size - len(out))
                if chunk:
                    out += chunk
                else:
                    self._file.close()
                    self._stage = 2
            else:
                out += self.suffix
                self._stage = 3
        return out

    def close(self) -> None:
        if self._file and not self._file.closed:
            self._file.close()


def _field(name: str, value, type_class: str = "primitive", multiple: bool = False) -> dict:
    return {"typeName": name, "multiple": multiple, "typeClass": type_class, "value": value}


def citation_metadata(spec: dict, title: str) -> dict:
    authors = spec.get("authors") or []
    contacts = spec.get("contacts") or []
    if not authors or not contacts or not spec.get("description"):
        raise UsageError("destination.create_dataset needs title, authors, contacts and description")
    author_values = []
    for author in authors:
        entry = {"authorName": _field("authorName", author["name"])}
        if author.get("affiliation"):
            entry["authorAffiliation"] = _field("authorAffiliation", author["affiliation"])
        if author.get("identifier"):
            entry["authorIdentifierScheme"] = _field("authorIdentifierScheme", author.get("scheme", "ORCID"),
                                                     "controlledVocabulary")
            entry["authorIdentifier"] = _field("authorIdentifier", author["identifier"])
        author_values.append(entry)
    contact_values = [{"datasetContactName": _field("datasetContactName", c["name"]),
                       "datasetContactEmail": _field("datasetContactEmail", c["email"])} for c in contacts]
    fields = [
        _field("title", title),
        _field("author", author_values, "compound", True),
        _field("datasetContact", contact_values, "compound", True),
        _field("dsDescription", [{"dsDescriptionValue": _field("dsDescriptionValue", spec["description"])}],
               "compound", True),
        _field("subject", spec.get("subjects") or ["Other"], "controlledVocabulary", True),
    ]
    if spec.get("keywords"):
        fields.append(_field("keyword", [{"keywordValue": _field("keywordValue", k)} for k in spec["keywords"]],
                             "compound", True))
    return {"datasetVersion": {"metadataBlocks": {"citation": {"displayName": "Citation Metadata",
                                                               "fields": fields}}}}


class DataverseBackend(Backend):
    name = "dataverse"
    capabilities = Capabilities(create_only=False, checksums=("md5", "sha1", "sha256", "sha512"), multipart=False,
                                resumable=False, versioning_ids=True, server_side_encryption=False,
                                empty_directories=False, overwrite=False)

    def __init__(self, base_url: str, *, token: Optional[str], dataset_pid: Optional[str] = None,
                 create_dataset: Optional[dict] = None, publish: bool = False, tab_ingest: bool = False,
                 timeout: int = 300, state_dir: Optional[str] = None, title: Optional[str] = None,
                 run_id: Optional[str] = None, workflow_id: Optional[str] = None,
                 activity_id: Optional[str] = None, retries: int = 5, reuse_released_files: bool = False,
                 log=None):
        if not base_url:
            raise UsageError("destination.base_url is required for the dataverse driver")
        if not dataset_pid and not create_dataset:
            raise UsageError("give destination.dataset_pid (existing dataset) or destination.create_dataset")
        if create_dataset and not create_dataset.get("dataverse"):
            raise UsageError("destination.create_dataset.dataverse (collection alias) is required")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.dataset_pid = dataset_pid
        self.create_spec = create_dataset
        self.publish = publish
        self.tab_ingest = tab_ingest
        self.timeout = timeout
        self.state_dir = state_dir
        self.title = title
        self.run_id = run_id
        self.workflow_id, self.activity_id, self.retries = workflow_id, activity_id, retries
        self.created_now = False
        self.published_now = False
        self._latest_state: Optional[str] = None
        self.reuse_released_files = reuse_released_files
        self._log = log or (lambda message: None)
        self._index: Optional[dict] = None
        self._attempted: set = set()

    # ------------------------------------------------------------------ http
    def _request(self, method: str, path: str, *, params: Optional[dict] = None, body=None,
                 content_type: Optional[str] = None, length: Optional[int] = None) -> dict:
        url = f"{self.base_url}/api/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"X-Dataverse-key": self._token, "Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        if length is not None:
            headers["Content-Length"] = str(length)
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raw, status = error.read(), error.code
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as error:
            raise TransientError(f"{method} {path}: {getattr(error, 'reason', error)}") from error
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"message": raw[:300].decode("utf-8", "replace")}
        if 200 <= status < 300:
            return payload
        message = str(payload.get("message", ""))
        if status in (401, 403):
            raise PermissionDenied(f"{method} {path}: HTTP {status} {message}")
        if status == 429 or status >= 500 or (status in (400, 409) and any(h in message for h in LOCK_HINTS)):
            raise TransientError(f"{method} {path}: HTTP {status} {message}")
        error = BackendError(f"{method} {path}: HTTP {status} {message}")
        error.status, error.message = status, message  # type: ignore[attr-defined]
        raise error

    # ------------------------------------------------------------------ dataset
    def describe(self) -> dict:
        return {"driver": self.name, "base_url": self.base_url, "dataset_pid": self.dataset_pid,
                "dataset_created_now": self.created_now, "publish": self.publish, "tab_ingest": self.tab_ingest,
                "reuse_released_files": self.reuse_released_files, "dataset_url": self._dataset_url()}

    def _dataset_url(self) -> Optional[str]:
        if not self.dataset_pid:
            return None
        return f"{self.base_url}/dataset.xhtml?persistentId={urllib.parse.quote(self.dataset_pid, safe=':/')}"

    def uri(self, key: str) -> str:
        """The file's own pointer once it exists in the dataset (PID or access URL); before
        that (dry run, planning) only the dataset and the intended name are known."""
        remote = (self._index or {}).get("by_key", {}).get(key)
        if remote is not None and remote.extra.get("file_id") is not None:
            return self._file_uri(remote.extra.get("file_pid"), remote.extra["file_id"])
        return f"{self._dataset_url() or self.base_url}#{key}"

    def _access_url(self, file_id) -> str:
        return f"{clean_base_url(self.base_url) or self.base_url}/api/access/datafile/{file_id}"

    def _file_uri(self, file_pid: Optional[str], file_id) -> str:
        # only doi: PIDs fit the metadata-uploads contract's URI schemes; Handles/PermaLinks
        # stay in storage.file_pid and the access URL is the uri
        if file_pid and str(file_pid).lower().startswith("doi:"):
            return str(file_pid)
        return self._access_url(file_id)

    def source(self, prefix: str, layout: str) -> dict:
        return {"driver": self.name, "base_url": clean_base_url(self.base_url), "dataset_pid": self.dataset_pid,
                "dataset_state": self.dataset_state(), "prefix": prefix}

    def dataset_state(self) -> str:
        """``released`` when published in this run or when the latest version (as last seen, and
        nothing added since) is released; otherwise ``draft``."""
        if self.published_now:
            return "released"
        return "released" if self._latest_state == "RELEASED" else "draft"

    def location(self, key: str, remote: Optional[dict]) -> dict:
        extra = dict((remote or {}).get("extra") or {})
        file_id = extra.get("file_id")
        current = (self._index or {}).get("by_file_id", {}).get(str(file_id)) if file_id is not None else None
        if current is not None:  # fresher (e.g. PID assigned when the dataset was published)
            extra.update({k: v for k, v in current.extra.items() if v not in (None, "")})
        released = (extra.get("released_file") or extra.get("version_state") == "RELEASED"
                    or (self.published_now and not extra.get("released_file")
                        and extra.get("dataset_pid", self.dataset_pid) == self.dataset_pid))
        if file_id is None:
            return {"uri": self.uri(key), "access_url": None, "public": None,
                    "storage": {"driver": self.name, "base_url": clean_base_url(self.base_url),
                                "dataset_pid": self.dataset_pid, "file_id": None,
                                "dataset_state": "released" if released else "draft", "file_pid": None}}
        public = (extra.get("restricted") is False) if released and extra.get("restricted") is not None else (
            None if released else False)
        return {"uri": self._file_uri(extra.get("file_pid"), file_id), "access_url": self._access_url(file_id),
                "public": public,
                "storage": {"driver": self.name, "base_url": clean_base_url(self.base_url),
                            "dataset_pid": extra.get("dataset_pid") or self.dataset_pid, "file_id": file_id,
                            "dataset_state": "released" if released else "draft",
                            "file_pid": extra.get("file_pid") or None}}

    def _state_file(self) -> Optional[str]:
        if not self.state_dir:
            return None
        return os.path.join(self.state_dir, "dataverse-dataset.json")

    def _remembered(self) -> Optional[dict]:
        path = self._state_file()
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError):
            return None
        return state if state.get("identity") == self._identity() else None

    def _identity(self) -> list:
        """What makes a retry 'the same upload': not the per-attempt title suffix (it may
        contain the upload id), but the collection, the configured title and the run."""
        return [self.base_url, self.create_spec.get("dataverse"), self.create_spec.get("title"), self.workflow_id,
                self.run_id, self.activity_id]

    def prepare(self) -> None:
        # checked here, not in __init__, so that a dry run needs no credentials
        if not self._token:
            raise UsageError("set DATAVERSE_API_TOKEN in the activity environment (it is never read from "
                             "the upload configuration)")
        if not self.dataset_pid and self.create_spec:
            remembered = self._remembered()
            if remembered and remembered.get("published"):
                raise UsageError(f"this upload already created and published dataset {remembered['dataset_pid']}; "
                                 "refusing to create another one (use destination.dataset_pid to add files to a "
                                 "new version, or remove the state directory to start a new dataset)")
            if remembered and self._is_draft(remembered["dataset_pid"]):
                self._log(f"  reusing draft dataset {remembered['dataset_pid']} created by an earlier attempt")
                self.dataset_pid = remembered["dataset_pid"]
            else:
                self._create_dataset()
        try:
            self._request("GET", "datasets/:persistentId/", params={"persistentId": self.dataset_pid})
        except BackendError as error:
            if getattr(error, "status", None) == 404:
                raise UsageError(f"dataset {self.dataset_pid} was not found at {self.base_url}") from error
            raise
        self.refresh()

    def _mark_published(self) -> None:
        path = self._state_file()
        if not path or not os.path.isfile(path):
            return
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        if state.get("dataset_pid") == self.dataset_pid:
            state["published"] = True
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)

    def _is_draft(self, pid: str) -> bool:
        """Only an unpublished dataset is reused: a published one is never silently extended."""
        from ..retry import with_retries

        try:
            response = with_retries(
                lambda: self._request("GET", "datasets/:persistentId/", params={"persistentId": pid}),
                self.retries, f"check dataset {pid}")
        except TransientError:
            raise
        except BackendError as error:
            if getattr(error, "status", None) == 404:
                return False  # deleted meanwhile: create a new one
            raise
        state = ((response.get("data") or {}).get("latestVersion") or {}).get("versionState")
        return state == "DRAFT"

    def _create_dataset(self) -> None:
        alias = self.create_spec["dataverse"]
        title = self.title or self.create_spec.get("title")
        if not title:
            raise UsageError("destination.create_dataset.title is required")
        metadata = citation_metadata(self.create_spec, title)
        # Creating a dataset is not idempotent: never retried automatically.
        response = self._request("POST", f"dataverses/{urllib.parse.quote(alias)}/datasets",
                                 body=json.dumps(metadata).encode("utf-8"), content_type="application/json")
        pid = (response.get("data") or {}).get("persistentId")
        if not pid:
            raise BackendError("Dataverse did not return a persistentId for the new dataset")
        self.dataset_pid, self.created_now = pid, True
        path = self._state_file()
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"identity": self._identity(), "title": title, "dataset_pid": pid}, handle)
        self._log(f"  created dataset {pid} in collection '{alias}' (draft)")

    def refresh(self) -> None:
        response = self._request("GET", "datasets/:persistentId/", params={"persistentId": self.dataset_pid})
        latest = (response.get("data") or {}).get("latestVersion") or {}
        files = latest.get("files") or []
        state = latest.get("versionState")
        self._latest_state = state
        by_key, by_checksum, by_file_id = {}, {}, {}
        for item in files:
            label = item.get("label") or (item.get("dataFile") or {}).get("filename")
            directory = (item.get("directoryLabel") or "").strip("/")
            key = f"{directory}/{label}" if directory else label
            remote = self._remote_from(item, key, "dataset-listing", version_state=state)
            by_key[key] = remote
            if remote.extra.get("file_id") is not None:
                by_file_id[str(remote.extra["file_id"])] = remote
            for method, value in remote.checksums.items():
                by_checksum[(method, value.lower())] = remote
        self._index = {"by_key": by_key, "by_checksum": by_checksum, "by_file_id": by_file_id}

    def _remote_from(self, item: dict, key: str, source: str, version_state: Optional[str] = "DRAFT") -> RemoteObject:
        data_file = item.get("dataFile") or {}
        checksum = data_file.get("checksum") or {}
        checksums = {}
        method = ALGORITHMS.get(str(checksum.get("type", "")).upper())
        if method and checksum.get("value"):
            checksums[method] = checksum["value"]
        if data_file.get("md5") and "md5" not in checksums:
            checksums["md5"] = data_file["md5"]
        file_id = data_file.get("id")
        file_pid = data_file.get("persistentId") or None
        return RemoteObject(key=key, size=data_file.get("filesize"), checksums=checksums,
                            version=str(file_id) if file_id is not None else None,
                            uri=self._file_uri(file_pid, file_id) if file_id is not None else self.uri(key),
                            source=source,
                            extra={"file_id": file_id, "label": item.get("label"), "file_pid": file_pid,
                                   "dataset_pid": self.dataset_pid, "version_state": version_state,
                                   "restricted": item.get("restricted", data_file.get("restricted"))})

    # ------------------------------------------------------------------ files
    def key_for(self, prefix: str, relpath: str) -> str:
        key = super().key_for(prefix, relpath)
        directory = os.path.dirname(key)
        if directory and not DIRECTORY_LABEL_RE.match(directory):
            raise UsageError(f"Dataverse folder names may only contain letters, digits, '_', '-', '.', spaces "
                             f"and '/': {directory!r}")
        return key

    def stat(self, key: str) -> Optional[RemoteObject]:
        if self._index is None:
            self.refresh()
        return self._index["by_key"].get(key)

    def _find_by_content(self, request: PutRequest) -> Optional[RemoteObject]:
        for method in ("md5", "sha256", "sha1", "sha512"):
            for (m, value), remote in self._index["by_checksum"].items():
                if m == method and value == request.local.get(method).lower():
                    return remote
        return None

    def put(self, request: PutRequest) -> RemoteObject:
        if request.overwrite:
            raise UsageError("Dataverse files are not overwritten by the uploader (use if_exists fail or skip)")
        if request.key in self._attempted:
            # a previous attempt may have reached the server before the connection dropped
            self.refresh()
            existing = self._index["by_key"].get(request.key)
            if existing is not None:
                existing.source = "dataset-listing-after-retry"
                return existing
        self._attempted.add(request.key)
        if self._index is None:
            self.refresh()
        if request.key in self._index["by_key"]:
            raise ConflictError("a file with this name already exists in the dataset")
        if self.reuse_released_files:
            reused = self._find_released(request)
            if reused is not None:
                return reused
        directory, filename = os.path.split(request.key)
        json_data = {"tabIngest": "true" if self.tab_ingest else "false",
                     "description": f"sha256:{request.local.sha256}"}
        if directory:
            json_data["directoryLabel"] = directory
        body = _MultipartBody({"jsonData": json.dumps(json_data)}, "file", filename, request.local.path,
                              request.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream")
        try:
            response = self._request("POST", "datasets/:persistentId/add", params={"persistentId": self.dataset_pid},
                                     body=body, content_type=body.content_type, length=body.length)
        except BackendError as error:
            message = getattr(error, "message", "")
            if getattr(error, "status", None) == 400 and ("already exists" in message or "duplicate" in message.lower()):
                self.refresh()
                existing = self._find_by_content(request)
                if existing is not None:
                    existing.source = "existing-duplicate"
                    existing.extra = dict(existing.extra, duplicate_of=existing.key)
                    return existing
            raise
        finally:
            body.close()
        files = (response.get("data") or {}).get("files") or []
        if not files:
            raise BackendError("Dataverse accepted the upload but returned no file description")
        item = files[0]
        stored_label = item.get("label") or (item.get("dataFile") or {}).get("filename")
        stored_dir = (item.get("directoryLabel") or "").strip("/")
        stored_key = f"{stored_dir}/{stored_label}" if stored_dir else stored_label
        remote = self._remote_from(item, stored_key, "upload-response")
        if stored_key != request.key:
            remote.extra["renamed_from"] = request.key
            raise ConflictError(f"Dataverse stored the file as '{stored_key}' (name clash; created concurrently?)")
        self._index["by_key"][stored_key] = remote
        self._latest_state = "DRAFT"  # adding a file creates (or extends) a draft version
        if remote.extra.get("file_id") is not None:
            self._index["by_file_id"][str(remote.extra["file_id"])] = remote
        for method, value in remote.checksums.items():
            self._index["by_checksum"][(method, value.lower())] = remote
        return remote

    def finalize(self, complete: bool) -> dict:
        info = {"dataset_pid": self.dataset_pid, "dataset_url": self._dataset_url(), "state": "DRAFT",
                "created_now": self.created_now}
        if not self.publish:
            info["note"] = "dataset left as draft (publish: false)"
            return info
        if not complete:
            info["note"] = "not published: some files failed"
            return info
        response = self._request("POST", "datasets/:persistentId/actions/:publish",
                                 params={"persistentId": self.dataset_pid, "type": "major"})
        data = response.get("data") or {}
        info["state"] = data.get("versionState", "RELEASED")
        self.published_now = info["state"] == "RELEASED"
        self._mark_published()
        try:  # file PIDs are usually minted at publication: read them for the upload record
            self.refresh()
        except Exception as error:  # noqa: BLE001 - publication succeeded; pointers fall back to access URLs
            self._log(f"WARNING: could not re-read the dataset after publication ({error}); file pointers use "
                      "access URLs")
        info["version"] = f"{data.get('versionNumber')}.{data.get('versionMinorNumber')}"
        return info

    # ------------------------------------------------------------------ reuse of released files
    def _find_released(self, request: PutRequest) -> Optional[RemoteObject]:
        """Search API lookup of an identical file in a released dataset version.

        Any error means "not found" (the file is uploaded normally). A hit is accepted only
        if its reported checksum(s) equal the local digest of the same algorithm, its size
        matches and the hit says it belongs to a published version; anything unknown is
        rejected. Only SHA-256 establishes identity (the pointer claims the SHA-256 of the
        stored bytes), so only installations computing SHA-256 can yield a hit."""
        seen = set()
        for method in ("sha256",):
            value = request.local.get(method)
            try:
                response = self._request("GET", "search", params={
                    "q": f'fileChecksumValue:"{value}"', "type": "file", "per_page": "10"})
            except Exception as error:  # noqa: BLE001 - reuse is an optimisation only
                self._log(f"WARNING: Dataverse search for an identical released file failed ({error}); "
                          "uploading normally")
                return None
            for hit in ((response.get("data") or {}).get("items") or []):
                if not isinstance(hit, dict) or str(hit.get("file_id")) in seen:
                    continue
                seen.add(str(hit.get("file_id")))
                remote = self._accept_hit(hit, request)
                if remote is not None:
                    self._log(f"  reusing released file {remote.extra['file_pid'] or remote.extra['file_id']} "
                              f"(dataset {remote.extra['dataset_pid']}) for {request.key}")
                    return remote
        return None

    def _accept_hit(self, hit: dict, request: PutRequest) -> Optional[RemoteObject]:
        file_id, dataset_pid = hit.get("file_id"), hit.get("dataset_persistent_id")
        if file_id in (None, "") or not dataset_pid:
            return None
        statuses = hit.get("publicationStatuses")
        if not isinstance(statuses, list) or "Published" not in statuses:
            return None  # unknown publication state: never reused
        if any(str(s).lower() in NOT_RELEASED_STATUSES for s in statuses):
            return None
        if hit.get("versionState") not in (None, "RELEASED") or hit.get("is_draft") not in (None, False):
            return None
        size = hit.get("size_in_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size != request.local.size:
            return None
        checks = {}
        checksum = hit.get("checksum") if isinstance(hit.get("checksum"), dict) else {}
        method = ALGORITHMS.get(str(checksum.get("type", "")).upper())
        if method and checksum.get("value"):
            checks[method] = checksum["value"]
        if hit.get("md5") and "md5" not in checks:
            checks["md5"] = hit["md5"]
        if "sha256" not in checks:
            return None  # MD5/SHA-1 alone cannot vouch for the SHA-256 the pointer records
        if hit.get("restricted") is not False:
            return None  # restricted or unknown: hub viewers could not use the pointer as one to public data
        for method, value in checks.items():
            if normalize(method, str(value)) != request.local.get(method).lower():
                return None
        if str(file_id).isdigit():
            file_id = int(file_id)
        file_pid = hit.get("file_persistent_id") or None
        return RemoteObject(key=request.key, size=size, checksums=checks, version=str(file_id),
                            uri=self._file_uri(file_pid, file_id), source=RELEASED_FILE,
                            extra={"file_id": file_id, "file_pid": file_pid, "dataset_pid": dataset_pid,
                                   "version_state": "RELEASED", "released_file": True,
                                   "restricted": hit.get("restricted")})
