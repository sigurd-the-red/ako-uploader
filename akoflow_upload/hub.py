"""Client of the AkôHub API (contract ``akoflow.metadata-uploads/v1`` §5–§6), stdlib only.

* ``lookup``: before any transfer, the SHA-256 of every data/derived/archive object is sent
  in batches of at most 1000 to ``POST /api/v1/data/lookup``. A known hash is not uploaded:
  the object is recorded with the hub's location (``stored: reused``, ``reused_from.via:
  hub``, ``verified: none`` – alpha: hub pointers are trusted, not re-checked).
* ``register``: after a complete upload, the upload record is sent to ``POST /api/v1/uploads``.

The bearer token is read only from the environment variable named by ``hub.token_env``;
it never appears in configuration, manifests, records or logs.
"""
from __future__ import annotations

import http.client
import json
import random
import unicodedata
import socket
import urllib.error
import urllib.request
from typing import Optional

from . import retry
from .errors import UsageError
from .records import valid_access_url, valid_uri

TIMEOUT_SECONDS = 30
ATTEMPTS = 3
BATCH = 1000


class HubError(Exception):
    pass


class _Retryable(HubError):
    pass


class HubClient:
    def __init__(self, url: str, *, token: Optional[str] = None, organization: str = "local", log=None,
                 timeout: float = TIMEOUT_SECONDS, attempts: int = ATTEMPTS):
        self.url = url.rstrip("/")
        self._token = token or None
        self.organization = organization
        self.timeout, self.attempts = timeout, attempts
        self._log = log or (lambda message: None)

    @classmethod
    def from_config(cls, hub: dict, env: dict, log=None) -> Optional["HubClient"]:
        if not hub.get("url"):
            return None
        token = env.get(hub["token_env"]) if hub.get("token_env") else None
        if token is not None:
            token = token.strip()
            if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in token):
                # never echo the value: it is a credential
                raise UsageError(f"the hub token in ${hub['token_env']} contains control characters "
                                 "(line breaks, tabs, …); set the variable to the bare token")
        return cls(hub["url"], token=token, organization=hub.get("organization") or "local", log=log)

    # ------------------------------------------------------------------ http
    def _once(self, method: str, path: str, body: Optional[dict]) -> dict:
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "X-AkoHub-Organization": self.organization}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read()[:300].decode("utf-8", "replace")
            message = f"{method} {path}: HTTP {error.code} {detail}".strip()
            if error.code == 429 or error.code >= 500:
                raise _Retryable(message) from error
            raise HubError(message) from error
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as error:
            raise _Retryable(f"{method} {path}: {getattr(error, 'reason', error)}") from error
        except (ValueError, http.client.HTTPException) as error:
            # e.g. an invalid header value: the message would contain the header (the token) - never shown
            raise HubError(f"{method} {path}: request failed ({type(error).__name__})") from None
        try:
            payload = json.loads(raw or b"{}")
        except ValueError as error:
            raise HubError(f"{method} {path}: response is not JSON") from error
        if not isinstance(payload, dict):
            raise HubError(f"{method} {path}: response is not a JSON object")
        return payload

    def _request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        delay = 1.0
        for attempt in range(1, self.attempts + 1):
            try:
                return self._once(method, path, body)
            except _Retryable as error:
                if attempt >= self.attempts:
                    raise HubError(f"{error} (after {self.attempts} attempts)") from error
                wait = delay * (0.5 + random.random() / 2)
                self._log(f"  hub: retry {attempt}/{self.attempts - 1} in {wait:.1f}s ({error})")
                retry.SLEEP(wait)
                delay *= 2
        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------------ API
    def lookup(self, hashes: list) -> dict:
        """{sha256: object} for the hashes the hub knows (unknown ones are absent)."""
        found: dict = {}
        unique = sorted(set(hashes))
        for start in range(0, len(unique), BATCH):
            batch = unique[start:start + BATCH]
            payload = self._request("POST", "/api/v1/data/lookup", {"sha256": batch})
            result = payload.get("found")
            if not isinstance(result, dict):
                raise HubError("lookup response has no 'found' object")
            for key, value in result.items():
                if key in batch and isinstance(value, dict):
                    found[key] = value
        return found

    def register(self, record: dict) -> dict:
        return self._request("POST", "/api/v1/uploads", record)


def check_identity(config: dict, env: dict) -> None:
    """With a hub configured, the record needs a workflow id the hub accepts (its id pattern)."""
    if not config["hub"].get("url"):
        return
    from .hub_validate import ID_RE

    workflow_id = config["provenance"].get("workflow_id") or env.get("AKOFLOW_WORKFLOW_ID")
    if not isinstance(workflow_id, str) or not ID_RE.fullmatch(workflow_id):
        shown = "missing" if not workflow_id else f"{str(workflow_id)[:80]!r} is not valid"
        raise UsageError(f"hub.url is set, so the upload record needs a workflow id ({shown}): set "
                         "provenance.workflow_id or AKOFLOW_WORKFLOW_ID to 1-200 characters [A-Za-z0-9._:@+=-] "
                         "starting with a letter or digit")


def choose_location(found: dict, *, sha256: str, size: int, driver: str, prefer: str) -> Optional[dict]:
    """The hub location to point to, or None (treated as a miss). Locations that could not be
    written into this upload's record (wrong size, invalid URI for this driver, e.g. a
    ``file:`` location for a non-local upload) are skipped."""
    if found.get("sha256") not in (None, sha256):
        return None
    if found.get("size") is not None and found.get("size") != size:
        return None
    candidates = [loc for loc in found.get("locations") or [] if isinstance(loc, dict)
                  and valid_uri(loc.get("uri"), driver) and valid_access_url(loc.get("access_url"))
                  and loc.get("public") in (True, False, None)
                  and isinstance(loc.get("storage") or {}, dict)]
    if not candidates:
        return None
    if prefer == "same-driver":
        for loc in candidates:
            if loc.get("driver") == driver:
                return loc
    return candidates[0]
