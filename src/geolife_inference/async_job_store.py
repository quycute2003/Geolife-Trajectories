"""Job status storage for the in-process Async queue."""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import http.client
import json
from queue import Empty, Full, LifoQueue
from threading import Lock
from time import monotonic, sleep
from urllib.parse import quote, urlencode, urlsplit


class JobStoreUnavailable(Exception):
    """The job store could not complete the operation."""


class MemoryJobStore:
    name = "memory"

    def __init__(self, max_jobs: int = 1000) -> None:
        self._max_jobs = max_jobs
        self._jobs: OrderedDict[str, dict] = OrderedDict()
        self._lock = Lock()

    def _trim(self) -> None:
        while len(self._jobs) > self._max_jobs:
            for job_id, record in self._jobs.items():
                if record["status"] in {"succeeded", "failed"}:
                    del self._jobs[job_id]
                    break
            else:
                break

    def create(self, record: dict) -> None:
        with self._lock:
            self._jobs[record["job_id"]] = record.copy()
            self._trim()

    def update(self, job_id: str, changes: dict) -> None:
        with self._lock:
            self._jobs[job_id].update(changes)
            self._trim()

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            record = self._jobs.get(job_id)
            return record.copy() if record is not None else None


_TIME_FIELDS = {"queued_at", "started_at", "finished_at", "expire_at"}
_TOKEN_PATH = "/computeMetadata/v1/instance/service-accounts/default/token"
_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)
_TIMEOUT_S = 2.0


def _encode_fields(record: dict) -> dict:
    fields = {}
    for name, value in record.items():
        if name == "job_id":
            continue
        if name in {"result", "error"}:
            name += "_json"
            if value is not None:
                try:
                    value = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                except (ValueError, TypeError):
                    raise JobStoreUnavailable from None
        if value is None:
            fields[name] = {"nullValue": None}
        elif name in _TIME_FIELDS:
            fields[name] = {"timestampValue": value}
        elif isinstance(value, int):
            fields[name] = {"integerValue": str(value)}
        elif isinstance(value, float):
            fields[name] = {"doubleValue": value}
        else:
            fields[name] = {"stringValue": value}
    return fields


def _decode_document(job_id: str, document: dict) -> dict:
    record = {"job_id": job_id}
    for name, field in document["fields"].items():
        kind, value = next(iter(field.items()))
        if kind == "integerValue":
            value = int(value)
        elif kind == "timestampValue":
            value = datetime.fromisoformat(value).isoformat()
        if name in {"result_json", "error_json"}:
            name = name.removesuffix("_json")
            if value is not None:
                value = json.loads(value)
        record[name] = value
    return record


class FirestoreJobStore:
    name = "firestore"

    def __init__(self, project: str, collection: str, *, ttl_s: int, emulator_host: str = "") -> None:
        if not project or not collection or "/" in project or "/" in collection:
            raise ValueError("Set FIRESTORE_PROJECT and a single FIRESTORE_COLLECTION name.")
        if ttl_s <= 0:
            raise ValueError("ASYNC_JOB_TTL_S must be positive.")
        self._collection_path = (
            f"/v1/projects/{quote(project, safe='')}/databases/(default)/documents/{quote(collection, safe='')}"
        )
        self._ttl = timedelta(seconds=ttl_s)
        self._emulator_host = emulator_host
        if emulator_host:
            address = urlsplit(f"//{emulator_host}")
            if not address.hostname or not address.port or address.path or address.username or address.query or address.fragment:
                raise ValueError("FIRESTORE_EMULATOR_HOST must be host:port.")
        self._connections: LifoQueue[http.client.HTTPConnection] = LifoQueue(maxsize=12)
        self._token_lock = Lock()
        self._token = ""
        self._token_refresh = 0.0

    def _access_token(self) -> str:
        with self._token_lock:
            now = monotonic()
            if self._token and now < self._token_refresh:
                return self._token
            connection = http.client.HTTPConnection("metadata.google.internal", timeout=_TIMEOUT_S)
            try:
                connection.request("GET", _TOKEN_PATH, headers={"Metadata-Flavor": "Google"})
                response = connection.getresponse()
                if response.status != 200 or response.getheader("Metadata-Flavor") != "Google":
                    raise JobStoreUnavailable
                token = json.loads(response.read())
                access_token = token["access_token"]
                expires_s = int(token["expires_in"])
                if not isinstance(access_token, str) or not access_token or expires_s <= 0:
                    raise JobStoreUnavailable
                self._token = access_token
                self._token_refresh = now + max(0, expires_s - min(60, expires_s / 2))
                return self._token
            except (*_TRANSPORT_ERRORS, ValueError, KeyError, TypeError):
                raise JobStoreUnavailable from None
            finally:
                connection.close()

    def _exchange(self, method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, bytes]:
        try:
            connection = self._connections.get_nowait()
        except Empty:
            if self._emulator_host:
                connection = http.client.HTTPConnection(self._emulator_host, timeout=_TIMEOUT_S)
            else:
                connection = http.client.HTTPSConnection("firestore.googleapis.com", timeout=_TIMEOUT_S)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            status, raw = response.status, response.read()
        except _TRANSPORT_ERRORS:
            connection.close()
            raise
        if connection.sock is not None:
            try:
                self._connections.put_nowait(connection)
            except Full:
                connection.close()
        return status, raw

    def _request(self, method: str, path: str, document: dict | None = None) -> tuple[int, bytes]:
        try:
            body = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8") if document else None
        except (ValueError, TypeError):
            raise JobStoreUnavailable from None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        for attempt in range(3):
            if attempt:
                sleep(0.1 * attempt)
            token = ""
            try:
                if not self._emulator_host:
                    token = self._access_token()
                    headers["Authorization"] = f"Bearer {token}"
                status, raw = self._exchange(method, path, body, headers)
            except (*_TRANSPORT_ERRORS, JobStoreUnavailable):
                continue
            if status == 401 and token:
                with self._token_lock:
                    if self._token == token:
                        self._token_refresh = 0.0
                continue
            if status in _RETRY_STATUSES:
                continue
            return status, raw
        raise JobStoreUnavailable

    def create(self, record: dict) -> None:
        job_id = record["job_id"]
        expire_at = (datetime.now(timezone.utc) + self._ttl).isoformat()
        document = {"fields": _encode_fields({**record, "expire_at": expire_at})}
        path = f"{self._collection_path}?{urlencode({'documentId': job_id})}"
        status, _ = self._request("POST", path, document)
        if status == 409 and self.get(job_id) == record:
            # The first attempt may have succeeded before the response was lost.
            return
        if status != 200:
            raise JobStoreUnavailable

    def update(self, job_id: str, changes: dict) -> None:
        fields = _encode_fields(changes)
        params = urlencode({"currentDocument.exists": "true", "updateMask.fieldPaths": list(fields)}, doseq=True)
        status, _ = self._request("PATCH", f"{self._collection_path}/{job_id}?{params}", {"fields": fields})
        if status != 200:
            raise JobStoreUnavailable

    def get(self, job_id: str) -> dict | None:
        status, raw = self._request("GET", f"{self._collection_path}/{job_id}")
        if status == 404:
            return None
        if status != 200:
            raise JobStoreUnavailable
        try:
            record = _decode_document(job_id, json.loads(raw))
            expires_at = datetime.fromisoformat(record.pop("expire_at"))
            if expires_at <= datetime.now(timezone.utc):
                return None
            return record
        except (ValueError, TypeError, AttributeError, KeyError, StopIteration):
            raise JobStoreUnavailable from None
