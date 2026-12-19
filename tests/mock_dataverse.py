"""Mock mínimo da Native API do Dataverse, só para testes offline do driver.

NÃO é o Dataverse real: reproduz apenas os endpoints/formatos usados pelo driver
(conforme o API Guide). Permite injeção de falhas para testar retry/timeout.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

API_TOKEN = "test-token"


class MockDataverse:
    def __init__(self, checksum_type: str = "MD5", corrupt_checksum: bool = False, file_pids: bool = False) -> None:
        self.lock = threading.Lock()
        self.checksum_type = checksum_type
        self.corrupt_checksum = corrupt_checksum  # responde com checksum errado no upload
        # como no Dataverse real, o PID do arquivo (se houver) só é atribuído na publicação;
        # até lá dataFile.persistentId é ""
        self.file_pids = file_pids
        self.search_extra: list[dict] = []  # hits adicionais devolvidos por toda busca (testes)
        self.dataverses: dict[str, dict] = {"root": {"published": True}, "parent": {"published": True}}
        self.datasets: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.faults: list[dict] = []  # {"method","pattern","status"|"drop","count","body"}
        self._next_id = 1
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    # ------------------------------------------------------------------ control
    def start(self) -> str:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # silencia
                pass

            def do_GET(self):
                mock._handle(self, "GET")

            def do_POST(self):
                mock._handle(self, "POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    def inject(self, method: str, pattern: str, *, status: int | None = None, drop: bool = False,
               drop_after: bool = False, delay: float = 0.0, count: int = 1, body: dict | None = None) -> None:
        """Falha as próximas `count` chamadas: HTTP `status`, conexão derrubada antes (`drop`) ou depois de
        processar (`drop_after`: o servidor grava e não responde), ou resposta lenta (`delay`)."""
        self.faults.append({"method": method, "pattern": re.compile(pattern), "status": status, "drop": drop,
                            "drop_after": drop_after, "delay": delay, "count": count, "body": body})

    def calls(self, method: str, pattern: str) -> list[dict]:
        rx = re.compile(pattern)
        return [r for r in self.requests if r["method"] == method and rx.search(r["path"])]

    # ------------------------------------------------------------------ http
    def _send(self, h: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        if getattr(h, "suppress_response", False):
            h.close_connection = True
            h.connection.close()
            return
        raw = json.dumps(payload).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def _err(self, h, status: int, msg: str) -> None:
        self._send(h, status, {"status": "ERROR", "message": msg})

    def _handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        url = urlparse(h.path)
        qs = {k: v[0] for k, v in parse_qs(url.query).items()}
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""

        action = None
        with self.lock:
            self.requests.append({"method": method, "path": url.path, "query": qs,
                                  "token": h.headers.get("X-Dataverse-key"),
                                  "ctype": h.headers.get("Content-Type", ""), "len": length,
                                  "body": body if len(body) < 4096 else b"<big>"})
            for f in self.faults:
                if f["count"] > 0 and f["method"] == method and f["pattern"].search(url.path):
                    f["count"] -= 1
                    action = f
                    break
        if action:  # fora do lock, para atrasos não serializarem as outras requisições
            if action["delay"]:
                time.sleep(action["delay"])
            if action["drop"]:
                h.close_connection = True
                h.connection.close()
                return
            if action["status"] is not None:
                return self._send(h, action["status"],
                                  action["body"] or {"status": "ERROR", "message": "injected"})
            if action["drop_after"]:
                h.suppress_response = True  # processa normalmente, mas não responde

        if h.headers.get("X-Dataverse-key") != API_TOKEN:
            return self._err(h, 401, "Bad api key ")

        p = url.path
        try:
            m = re.fullmatch(r"/api/(?:v1/)?dataverses/([^/]+)", p)
            if m and method == "GET":
                alias = m.group(1)
                if alias in self.dataverses:
                    return self._send(h, 200, {"status": "OK", "data": {"alias": alias}})
                return self._err(h, 404, f"Can't find dataverse with identifier='{alias}'")
            if m and method == "POST":
                parent, meta = m.group(1), json.loads(body or b"{}")
                if parent not in self.dataverses:
                    return self._err(h, 404, f"Can't find dataverse with identifier='{parent}'")
                if meta.get("alias") in self.dataverses:
                    return self._err(h, 400, "Validation Failed: Alias is already in use.")
                if not meta.get("dataverseContacts"):
                    return self._err(h, 400, "Validation Failed: dataverseContacts missing")
                self.dataverses[meta["alias"]] = {"published": False, "meta": meta}
                return self._send(h, 201, {"status": "OK", "data": {"alias": meta["alias"]}})

            m = re.fullmatch(r"/api/(?:v1/)?dataverses/([^/]+)/actions/:publish", p)
            if m and method == "POST":
                self.dataverses[m.group(1)]["published"] = True
                return self._send(h, 200, {"status": "OK", "data": {"alias": m.group(1)}})

            m = re.fullmatch(r"/api/(?:v1/)?dataverses/([^/]+)/datasets", p)
            if m and method == "POST":
                dv = m.group(1)
                if dv not in self.dataverses:
                    return self._err(h, 404, f"Can't find dataverse with identifier='{dv}'")
                meta = json.loads(body)
                fields = {f["typeName"]: f for f in
                          meta["datasetVersion"]["metadataBlocks"]["citation"]["fields"]}
                missing = [k for k in ("title", "author", "datasetContact", "dsDescription", "subject")
                           if k not in fields]
                if missing:
                    return self._err(h, 400, f"Validation Failed: missing {missing}")
                with self.lock:
                    n = self._next_id
                    self._next_id += 1
                pid = f"doi:10.5072/FK2/MOCK{n:04d}"
                self.datasets[pid] = {"id": n, "dataverse": dv, "meta": meta, "files": [],
                                      "published": False}
                return self._send(h, 201, {"status": "OK", "data": {"id": n, "persistentId": pid}})

            if re.fullmatch(r"/api/(?:v1/)?search", p) and method == "GET":
                return self._search(h, qs)

            pid = qs.get("persistentId")
            if p.startswith("/api/datasets/:persistentId") or p.startswith("/api/v1/datasets/:persistentId"):
                ds = self.datasets.get(pid)
                if ds is None:
                    return self._err(h, 404, f"Dataset with Persistent ID {pid} not found.")

                if method == "POST" and p.endswith("/add"):
                    return self._add_file(h, ds, body)
                if method == "GET" and p.endswith("/files"):
                    return self._send(h, 200, {"status": "OK", "data": ds["files"]})
                if method == "GET":
                    return self._send(h, 200, {"status": "OK", "data": {
                        "id": ds["id"], "persistentId": pid,
                        "latestVersion": {"versionState": "RELEASED" if ds["published"] else "DRAFT",
                                          "files": ds["files"]}}})
                if method == "POST" and p.endswith("/actions/:publish"):
                    if not self.dataverses[ds["dataverse"]]["published"]:
                        return self._err(h, 403, "Cannot publish as the parent dataverse is not published.")
                    ds["published"] = True
                    if self.file_pids:
                        for f in ds["files"]:
                            if not f["dataFile"].get("persistentId"):
                                f["dataFile"]["persistentId"] = f"{pid}/F{f['dataFile']['id']}"
                    return self._send(h, 200, {"status": "OK", "data": {
                        "persistentId": pid, "versionNumber": 1, "versionMinorNumber": 0,
                        "versionState": "RELEASED"}})
            return self._err(h, 404, f"mock: no route {method} {p}")
        except Exception as exc:  # noqa: BLE001
            return self._err(h, 500, f"mock crashed: {exc!r}")

    def _add_file(self, h, ds: dict, body: bytes) -> None:
        msg = BytesParser().parsebytes(
            b"Content-Type: " + h.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        file_bytes, filename, json_data = None, None, {}
        for part in msg.iter_parts() if hasattr(msg, "iter_parts") else msg.get_payload():
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                file_bytes, filename = part.get_payload(decode=True), part.get_filename()
            elif name == "jsonData":
                json_data = json.loads(part.get_payload(decode=True) or b"{}")
        if file_bytes is None:
            return self._err(h, 400, "You must upload a file or provide a storageidentifier, filename, and mimetype.")

        algo = {"MD5": "md5", "SHA-1": "sha1", "SHA-256": "sha256", "SHA-512": "sha512"}[self.checksum_type]
        digest = hashlib.new(algo, file_bytes).hexdigest()
        reported = ("0" * len(digest)) if self.corrupt_checksum else digest
        dirlabel = json_data.get("directoryLabel") or None
        with self.lock:
            for f in ds["files"]:
                if f["dataFile"]["checksum"]["value"] == digest:
                    return self._err(h, 400, f"This file already exists in the dataset (duplicate of '{f['label']}').")
            label, existing = filename, {(f.get("directoryLabel"), f["label"]) for f in ds["files"]}
            i = 0
            while (dirlabel, label) in existing:
                i += 1
                stem, dot, ext = filename.rpartition(".")
                label = f"{stem}-{i}.{ext}" if dot else f"{filename}-{i}"
            entry = {"description": json_data.get("description", ""), "label": label,
                     "restricted": False, "version": 1, "datasetVersionId": 1,
                     "dataFile": {"id": self._file_id(), "filename": label, "persistentId": "",
                                  "filesize": len(file_bytes), "md5": hashlib.md5(file_bytes).hexdigest(),
                                  "checksum": {"type": self.checksum_type, "value": reported}}}
            if dirlabel:
                entry["directoryLabel"] = dirlabel
            entry["_sent_json"] = json_data  # só para asserts do mock (campo extra inofensivo)
            ds["files"].append(entry)
        return self._send(h, 200, {"status": "OK", "data": {"files": [entry]}})

    # ------------------------------------------------------------------ helpers (testes)
    def _file_id(self) -> int:
        self._next_file_id = getattr(self, "_next_file_id", 1000) + 1
        return self._next_file_id

    def seed_dataset(self, files: dict, *, published: bool = True) -> str:
        """Cria diretamente um dataset com arquivos {nome: bytes} (sem passar pela API)."""
        with self.lock:
            n = self._next_id
            self._next_id += 1
        pid = f"doi:10.5072/FK2/SEED{n:04d}"
        entries = []
        for name, data in files.items():
            algo = {"MD5": "md5", "SHA-1": "sha1", "SHA-256": "sha256", "SHA-512": "sha512"}[self.checksum_type]
            file_id = self._file_id()
            entries.append({"label": name, "restricted": False, "description": "",
                            "dataFile": {"id": file_id, "filename": name, "filesize": len(data),
                                         "persistentId": f"{pid}/F{file_id}" if published and self.file_pids else "",
                                         "md5": hashlib.md5(data).hexdigest(),
                                         "checksum": {"type": self.checksum_type,
                                                      "value": hashlib.new(algo, data).hexdigest()}}})
        self.datasets[pid] = {"id": n, "dataverse": "parent", "meta": {}, "files": entries, "published": published}
        return pid

    def _search(self, h, qs: dict) -> None:
        """GET /api/search?q=fileChecksumValue:"<hex>"&type=file – formato dos resultados de arquivo do
        Search API (name, type, url, file_id, size_in_bytes, md5, checksum, file_persistent_id,
        dataset_persistent_id, publicationStatuses). NÃO é o Solr do Dataverse."""
        m = re.fullmatch(r'fileChecksumValue:"([0-9a-fA-F]+)"', qs.get("q", ""))
        if not m or qs.get("type") != "file":
            return self._err(h, 400, "mock: unsupported search")
        wanted = m.group(1).lower()
        items = []
        for pid, ds in self.datasets.items():
            for f in ds["files"]:
                df = f["dataFile"]
                if wanted not in (df["checksum"]["value"].lower(), df["md5"].lower()):
                    continue
                items.append({
                    "name": f["label"], "type": "file", "url": f"/api/access/datafile/{df['id']}",
                    "file_id": str(df["id"]), "size_in_bytes": df["filesize"], "md5": df["md5"],
                    "checksum": dict(df["checksum"]), "file_persistent_id": df.get("persistentId") or "",
                    "dataset_persistent_id": pid,
                    "restricted": f.get("restricted", False),
                    "publicationStatuses": ["Published"] if ds["published"] else ["Unpublished", "Draft"]})
        items.extend(self.search_extra)
        limit = int(qs.get("per_page") or 10)
        return self._send(h, 200, {"status": "OK", "data": {"q": qs.get("q"), "total_count": len(items),
                                                           "start": 0, "items": items[:limit]}})
