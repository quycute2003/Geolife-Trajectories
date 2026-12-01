"""Local GeoLife ride simulator using the PostgreSQL inference API."""
import argparse
from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import ExitStack, closing, contextmanager
import errno
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import socket
from socketserver import ThreadingMixIn
import sqlite3
import subprocess
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode
import webbrowser
from wsgiref.simple_server import WSGIServer, make_server

try:
    from .api import DEFAULT_MODEL_VERSION, HEALTH_PATH, HISTORY_INFER_PATH, MAX_BODY_BYTES, VERSION_PATH, create_app
    from .clustering import MODEL_VERSIONS
    from .postgres import DEFAULT_SNAPSHOT, HistoryUnavailable, PostgresHistory
except ImportError:
    DEFAULT_MODEL_VERSION = "dbscan-v1"
    HEALTH_PATH = "/health"
    HISTORY_INFER_PATH = "/v2/locations/infer"
    MAX_BODY_BYTES = 20 * 1024 * 1024
    VERSION_PATH = "/version"
    MODEL_VERSIONS = ("heuristic-v1", "dbscan-v1")
    DEFAULT_SNAPSHOT = "geolife-1.3"
    create_app = None
    PostgresHistory = None

    class HistoryUnavailable(Exception):
        pass


_FILE = Path(__file__).resolve()
ROOT = _FILE.parents[2] if (_FILE.parents[2] / "ride-booking").is_dir() else _FILE.parent
LOCAL_SNAPSHOT = ROOT / "artifacts/cp2/postgres-local"
RESTORED_POSTGRES = ROOT / "artifacts/cp2/postgres-knative-rehearsal"
RESTORE_LOG = ROOT / "artifacts/cp2/knative-postgres-restored.log"
LOCAL_DSN = "host=127.0.0.1 port=55433 dbname=postgres user=geolife"
FULL_SNAPSHOT = "geolife-1.3-full-v1"
REGISTRY_NAME = "geolife-home-office"
REGISTRY_DIR = ROOT / "artifacts/cp2/mlflow"
INFERENCE_METHODS = {HISTORY_INFER_PATH: "POST", HEALTH_PATH: "GET", VERSION_PATH: "GET"}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/styles.css": ("styles.css", "text/css"),
    "/fixtures.js": ("fixtures.js", "text/javascript"),
    "/map.js": ("map.js", "text/javascript"),
    "/booking.js": ("booking.js", "text/javascript"),
}


class LocalServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def request_json(port, method, path, *, body=None, headers=None, timeout=60):
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        raw = response.read(MAX_BODY_BYTES + 1)
        if len(raw) > MAX_BODY_BYTES:
            raise ValueError("Upstream response too large")
        payload = json.loads(raw) if response.headers.get_content_type() == "application/json" else None
        return response.status, payload


def forward_inference(environ, path, port, route_host, snapshot):
    method = environ["REQUEST_METHOD"]
    expected = INFERENCE_METHODS[path]
    if method != expected:
        return 405, {"error": {"code": "method_not_allowed"}}, [("Allow", expected)]
    headers = {"Host": route_host}
    body = None
    if method == "POST":
        try:
            length = int(environ.get("CONTENT_LENGTH", ""))
            if length < 0:
                raise ValueError
        except ValueError:
            return 400, {"error": {"code": "malformed_payload"}}, []
        if length > MAX_BODY_BYTES:
            return 413, {"error": {"code": "payload_too_large"}}, []
        body = environ["wsgi.input"].read(length)
        if len(body) != length:
            return 400, {"error": {"code": "malformed_payload"}}, []
        headers["Content-Type"] = environ.get("CONTENT_TYPE", "")
        headers["Content-Encoding"] = environ.get("HTTP_CONTENT_ENCODING", "identity")
    try:
        status, result = request_json(port, method, path, body=body, headers=headers)
        if 400 <= status <= 599:
            return status, result if isinstance(result, dict) else {"error": {"code": "knative_http_error"}}, []
        if status == 200 and isinstance(result, dict):
            if path == HISTORY_INFER_PATH and result.get("data_snapshot_id") != snapshot:
                return 502, {"error": {"code": "snapshot_mismatch"}}, []
            return status, result, []
    except (OSError, HTTPException, ValueError):
        pass
    return 502, {"error": {"code": "kourier_unavailable"}}, []


def read_registry_file(alias, registry_file):
    try:
        data = json.loads(Path(registry_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        for item in data["models"]:
            if item.get("algorithm") == alias:
                manifest = item.get("manifest", {})
                tags = {
                    "model_version": manifest.get("model_version", alias),
                    "data_snapshot_id": manifest.get("data_snapshot_id"),
                    "config_sha256": manifest.get("config_sha256"),
                    "pipeline_version": manifest.get("pipeline_version"),
                }
                return {"version": str(item.get("registry_version", "")), "status": "READY",
                        "tags": tags, "source": "snapshot"}
    if isinstance(data, dict) and isinstance(data.get(alias), dict):
        entry = data[alias]
        tags = entry.get("tags") or {
            "model_version": entry.get("algorithm", alias),
            "data_snapshot_id": entry.get("snapshot"),
            "config_sha256": entry.get("config_sha256"),
            "pipeline_version": entry.get("pipeline_version"),
        }
        return {"version": str(entry.get("version", "")), "status": entry.get("status", "READY"),
                "tags": tags, "source": entry.get("source", "snapshot")}
    return None


def read_registry(alias, port, registry_file=None):
    if registry_file is not None:
        return read_registry_file(alias, registry_file)
    params = urlencode({"name": REGISTRY_NAME, "alias": alias})
    try:
        status, response = request_json(port, "GET", f"/api/2.0/mlflow/registered-models/alias?{params}", timeout=3)
        if status == 200:
            version = response["model_version"]
            tags = {tag["key"]: tag["value"] for tag in version.get("tags", [])}
            return {"version": version["version"], "status": version["status"], "tags": tags, "source": "api"}
        if status == 404:
            return None
    except (OSError, HTTPException, ValueError, TypeError, KeyError):
        pass

    # Read through the installed MLflow client when the local registry HTTP service is off.
    client_python = ROOT / ".venv-registry/Scripts/python.exe"
    registry_db = REGISTRY_DIR / "mlflow.db"
    if not client_python.is_file() or not registry_db.is_file():
        return None
    program = (
        "import json,sys; from mlflow import MlflowClient; "
        "v=MlflowClient(registry_uri=sys.argv[1]).get_model_version_by_alias(*sys.argv[2:]); "
        "print(json.dumps(dict(version=v.version,status=v.status,tags=v.tags,source='store')))"
    )
    try:
        result = subprocess.run(
            [str(client_python), "-X", "utf8", "-c", program, f"sqlite:///{registry_db.as_posix()}", REGISTRY_NAME, alias],
            capture_output=True, encoding="utf-8", check=True, timeout=15,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def host_allowed(host, server_port, allow_host_suffixes=()):
    accepted = {name for host_name in ("localhost", "127.0.0.1")
                for name in (host_name, f"{host_name}:{server_port}")}
    if host in accepted:
        return True
    hostname = host.split(":", 1)[0]
    if not re.fullmatch(r"[a-z0-9.-]+", hostname):
        return False
    return any(hostname.endswith(suffix) and len(hostname) > len(suffix) for suffix in allow_host_suffixes)


def create_booking_app(
    history, *, model_version=DEFAULT_MODEL_VERSION, knative=None, registry_port=5001,
    registry_file=None, user_ids=None, allow_host_suffixes=(),
):
    inference_api = None if knative else create_app(
        ROOT / "openapi.yaml", history, model_version=model_version, enable_inline=False,
    )
    assets = {path: (ROOT / "ride-booking" / name, media_type)
              for path, (name, media_type) in ASSETS.items()}
    startup_users = tuple(user_ids) if user_ids is not None else None

    def respond(start_response, status, body, media_type="application/json", headers=()):
        start_response(status, [
            ("Content-Type", f"{media_type}; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            *headers,
        ])
        return [body]

    def respond_json(start_response, status, body, headers=()):
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Upstream Error"
        return respond(start_response, f"{status} {reason}", json.dumps(body).encode(), headers=headers)

    def app(environ, start_response):
        # Keep GPS results on the loopback origin, including when a browser supplies a custom Host.
        host = environ.get("HTTP_HOST", "").lower()
        path = environ.get("PATH_INFO", "")
        if (not host_allowed(host, environ["SERVER_PORT"], allow_host_suffixes)
                or (path not in assets and environ.get("HTTP_SEC_FETCH_SITE") == "cross-site")):
            return respond(start_response, "403 Forbidden", b'{"error":"local_access_only"}')

        if path in INFERENCE_METHODS:
            if knative:
                status, body, headers = forward_inference(environ, path, *knative, history.snapshot_id)
                return respond_json(start_response, status, body, [*headers, ("X-GeoLife-Serving", "knative")])

            def local_response(status, headers):
                return start_response(status, [*headers, ("X-GeoLife-Serving", "local")])

            return inference_api(environ, local_response)
        if path not in assets and path not in ("/booking/users", "/booking/registry"):
            return respond(start_response, "404 Not Found", b'{"error":"not_found"}')
        if environ["REQUEST_METHOD"] != "GET":
            return respond(start_response, "405 Method Not Allowed", b'{"error":"method_not_allowed"}',
                           headers=[("Allow", "GET")])
        if path in assets:
            file, media_type = assets[path]
            return respond(start_response, "200 OK", file.read_bytes(), media_type)
        if path == "/booking/registry":
            alias = parse_qs(environ.get("QUERY_STRING", "")).get("algorithm", [""])[0]
            if alias not in MODEL_VERSIONS:
                return respond_json(start_response, 400, {"error": "unknown_model"})
            entry = read_registry(alias, registry_port, registry_file=registry_file)
            if not entry:
                return respond_json(start_response, 503, {"error": "registry_unavailable"})
            tags = entry["tags"]
            return respond_json(start_response, 200, {
                "name": REGISTRY_NAME, "version": entry["version"], "status": entry["status"], "source": entry["source"],
                "algorithm": tags.get("model_version"), "snapshot": tags.get("data_snapshot_id"),
                "config_sha256": tags.get("config_sha256"), "pipeline_version": tags.get("pipeline_version"),
            })
        try:
            users = startup_users if startup_users is not None else history.list_users()
        except HistoryUnavailable:
            return respond(start_response, "503 Service Unavailable", b'{"error":"history_unavailable"}')
        return respond_json(start_response, 200, {"user_ids": users, "serving": "knative" if knative else "local"})

    return app


def postgres_port_in_use():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", 55433))
    except OSError as error:
        if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
            return True
        raise
    return False


@contextmanager
def managed_postgres(data, log):
    version = (data / "PG_VERSION").read_text(encoding="ascii").strip()
    windows_pg_ctl = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "PostgreSQL" / version / "bin/pg_ctl.exe"
    pg_ctl = str(windows_pg_ctl) if windows_pg_ctl.is_file() else shutil.which("pg_ctl")
    if pg_ctl is None:
        raise RuntimeError("pg_ctl not found. Start PostgreSQL and set GEOLIFE_POSTGRES_DSN.")

    command = [pg_ctl, "-D", str(data)]
    status = subprocess.run([*command, "status"], capture_output=True, check=False).returncode
    if status not in (0, 3):
        raise RuntimeError("Could not check the local PostgreSQL cluster status.")
    started_here = status == 3
    if started_here and postgres_port_in_use():
        if not (data / "postmaster.pid").is_file():
            raise RuntimeError("Port 55433 is already in use. Check which PostgreSQL instance owns it.")
        # Some Windows sessions cannot see a postmaster started in another session. Avoid starting it twice.
        started_here = False
    if started_here:
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            subprocess.run([*command, "-l", str(log), "-o",
                            "-h 127.0.0.1 -p 55433 -c unix_socket_directories= -c default_transaction_read_only=on",
                            "-w", "start"], check=True, creationflags=flags)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"Could not start the GeoLife PostgreSQL database. See {log}.") from error
    try:
        yield
    finally:
        if started_here:
            subprocess.run([*command, "-m", "fast", "-w", "stop"], check=False)


@contextmanager
def local_history(default_snapshot=DEFAULT_SNAPSHOT):
    from psycopg.conninfo import make_conninfo

    dsn = os.environ.get("GEOLIFE_POSTGRES_DSN")
    snapshot = os.environ.get("GEOLIFE_SNAPSHOT_ID")
    if dsn:
        yield PostgresHistory(dsn, snapshot or default_snapshot)
        return

    data, passfile = LOCAL_SNAPSHOT / "data", LOCAL_SNAPSHOT / "pgpass.conf"
    if not (data / "PG_VERSION").is_file() or not passfile.is_file():
        raise RuntimeError("Set GEOLIFE_POSTGRES_DSN and GEOLIFE_SNAPSHOT_ID for an imported GeoLife database.")
    with managed_postgres(data, LOCAL_SNAPSHOT / "booking-postgres.log"):
        # libpq opens the passfile without sending its contents to app logs or browser responses.
        yield PostgresHistory(make_conninfo(LOCAL_DSN, passfile=str(passfile)), snapshot or FULL_SNAPSHOT)


@contextmanager
def knative_history(context, namespace):
    from psycopg import ProgrammingError
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    snapshot = os.environ.get("GEOLIFE_SNAPSHOT_ID") or FULL_SNAPSHOT
    dsn = os.environ.get("GEOLIFE_POSTGRES_DSN")
    if dsn:
        yield PostgresHistory(dsn, snapshot)
        return

    try:
        secret = subprocess.run([
            "kubectl", "--context", context, "--namespace", namespace, "get", "secret", "geolife-postgres",
            "-o", "jsonpath={.data.dsn}", "--request-timeout=5s",
        ], capture_output=True, check=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            f"Could not read the PostgreSQL Secret in {namespace}. Set GEOLIFE_POSTGRES_DSN for the database serving Knative."
        ) from error

    try:
        settings = conninfo_to_dict(b64decode(secret, validate=True).decode())
    except (Base64Error, UnicodeError, ValueError, ProgrammingError):
        settings = {}
    if not settings.get("host"):
        raise RuntimeError("The Knative PostgreSQL Secret has no usable DSN. Set GEOLIFE_POSTGRES_DSN for the booking app.")
    if settings["host"] == "host.docker.internal":
        settings["host"] = "127.0.0.1"
        settings.pop("hostaddr", None)
    history = PostgresHistory(make_conninfo(**settings), snapshot)
    restored_data = RESTORED_POSTGRES / "data"
    if (settings["host"], settings.get("port")) == ("127.0.0.1", "55433") and (restored_data / "PG_VERSION").is_file():
        if not RESTORE_LOG.is_file() or "PostgreSQL import and read-only access established." not in RESTORE_LOG.read_text(
                encoding="utf-8", errors="replace"):
            raise RuntimeError(f"The Knative PostgreSQL restore has not finished. Progress: {RESTORE_LOG}")
        with managed_postgres(restored_data, RESTORED_POSTGRES / "booking-postgres.log"):
            yield history
        return
    yield history


def load_user_ids_from_file(path):
    source = Path(path)
    if source.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute("SELECT DISTINCT user_id FROM gps_points ORDER BY user_id").fetchall()
        return [user_id for (user_id,) in rows]
    data = json.loads(source.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("user_ids"), list):
        data = data["user_ids"]
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise RuntimeError(f"Expected a JSON list of user_id strings in {source}.")
    return data


@contextmanager
def kourier_forward(context, port):
    def listening():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            return False

    if listening():
        yield
        return
    command = ["kubectl"]
    if context:
        command.extend(["--context", context])
    command.extend(["-n", "kourier-system", "port-forward", "service/kourier-internal", f"{port}:80", "--address", "127.0.0.1"])
    with subprocess.Popen(command, cwd=ROOT) as process:
        try:
            deadline = monotonic() + 15
            while process.poll() is None and monotonic() < deadline:
                if listening():
                    break
                sleep(0.25)
            else:
                raise RuntimeError("Kourier port-forward failed. Check the Kubernetes context and Kourier service.")
            yield
        finally:
            if process.poll() is None:
                process.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Open the local demo in the default browser.")
    parser.add_argument("--knative", action="store_true", help="Send inference requests to Kourier's live Knative Route.")
    parser.add_argument("--context", default="docker-desktop", help="Kubernetes context for Kourier port-forward (empty uses current context)")
    parser.add_argument("--namespace", default="geolife-knative-postgres", help="Knative inference namespace")
    parser.add_argument("--snapshot", default=os.environ.get("GEOLIFE_SNAPSHOT_ID") or FULL_SNAPSHOT,
                        help="Expected snapshot ID served by Knative")
    parser.add_argument("--users-file", type=Path, help="Read Knative user IDs from a JSON list or SQLite snapshot instead of connecting to PostgreSQL")
    parser.add_argument("--full-geolife-users", action="store_true",
                        help="Use the verified 182 GeoLife user IDs (000..181) without direct TCP access to private Cloud SQL")
    parser.add_argument("--kourier-port", type=int, default=18081)
    parser.add_argument("--mlflow-port", type=int, default=5001)
    parser.add_argument("--registry-file", type=Path, help="Read MLflow alias metadata from an exported JSON file")
    parser.add_argument("--allow-cloudshell-preview", action="store_true",
                        help="Allow Google Cloud Shell Web Preview Host headers (*.cloudshell.dev)")
    args = parser.parse_args()
    try:
        with ExitStack() as stack:
            knative = None
            users = None
            if args.knative:
                if args.users_file:
                    users = load_user_ids_from_file(args.users_file)
                    history = SimpleNamespace(snapshot_id=args.snapshot)
                elif args.full_geolife_users:
                    users = [f"{index:03d}" for index in range(182)]
                    history = SimpleNamespace(snapshot_id=args.snapshot)
                else:
                    history = stack.enter_context(knative_history(args.context, args.namespace))
                stack.enter_context(kourier_forward(args.context, args.kourier_port))
                knative = (args.kourier_port, f"geolife-inference.{args.namespace}.svc.cluster.local")
            else:
                history = stack.enter_context(local_history())
            if users is None:
                users = history.list_users()
            if not users:
                raise RuntimeError(f"No GeoLife users in snapshot {history.snapshot_id!r}.")
            allow_suffixes = (".cloudshell.dev",) if args.allow_cloudshell_preview else ()
            app = create_booking_app(
                history, model_version=os.environ.get("MODEL_VERSION", DEFAULT_MODEL_VERSION),
                knative=knative, registry_port=args.mlflow_port, registry_file=args.registry_file,
                user_ids=users, allow_host_suffixes=allow_suffixes,
            )
            with make_server("127.0.0.1", args.port, app, server_class=LocalServer) as server:
                url = f"http://127.0.0.1:{server.server_port}/"
                print(f"GeoLife: {url} ({len(users)} users, snapshot {history.snapshot_id})", flush=True)
                if knative:
                    print(f"Inference: Kourier at 127.0.0.1:{knative[0]} -> {knative[1]}", flush=True)
                if args.open:
                    webbrowser.open(url)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
    except HistoryUnavailable:
        parser.exit(1, "Could not read the GeoLife PostgreSQL snapshot. Check the local connection and the imported schema.\n")
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
