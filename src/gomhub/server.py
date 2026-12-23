"""Small authenticated HTTP API. Put TLS (or a private network) in front for team access."""
import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import policy
from .store import Store

log = logging.getLogger("gomhub.server")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def text(value, name, limit, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise HttpError(400, f"invalid {name}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise HttpError(400, f"invalid {name}") from None
    return value


def parse_snapshot(body):
    files, scope = body.get("files"), body.get("scope")
    if not isinstance(files, list) or not isinstance(scope, list) or not scope or len(scope) > 200:
        raise HttpError(400, "files and scope are required")
    clean = []
    for f in files:
        if not isinstance(f, dict):
            raise HttpError(400, "invalid file")
        item = {"path": text(f.get("path"), "path", 500),
                "content": text(f.get("content"), "content", policy.MAX_BODY_BYTES, False),
                "git_status": f.get("git_status")}
        if item["content"] is None or item["git_status"] not in ("committed", "modified", "untracked"):
            raise HttpError(400, "invalid file")
        if f.get("sha256") != policy.sha256(item["content"]):
            raise HttpError(400, "hash mismatch")
        clean.append(item)
    scope = [policy.clean_path(s) for s in scope]
    policy.check_files(clean, scope)
    summary = text(body.get("summary"), "summary", policy.MAX_SUMMARY_CHARS, False) or None
    if summary and policy.find_secret(summary):
        raise policy.PolicyError("summary: possible secret")
    source = body.get("summary_source")
    if source not in ("status_file", "response_excerpt", "none") or (source == "none") != (not summary):
        raise HttpError(400, "invalid summary_source")
    return {"branch": text(body.get("branch"), "branch", 250),
            "base_commit": text(body.get("base_commit"), "base_commit", 64),
            "captured_at": text(body.get("captured_at"), "captured_at", 40, False),
            "summary": summary, "summary_source": source, "scope": scope, "files": clean}


class Handler(BaseHTTPRequestHandler):
    server_version = "gomhub"
    sys_version = ""
    timeout = 20

    def log_message(self, *args):
        pass  # default logging would include query strings

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        try:
            size = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            raise HttpError(411, "Content-Length required") from None
        if size < 0 or size > policy.MAX_BODY_BYTES:
            raise HttpError(413, "payload too large")
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, RecursionError):
            raise HttpError(400, "invalid JSON") from None
        if not isinstance(data, dict):
            raise HttpError(400, "invalid JSON")
        return data

    def handle_any(self):
        store, member, status = Store(self.server.db_path), None, 500
        route = "?"
        try:
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if self.command == "GET" and url.path == "/healthz":
                status, route, data = 200, "healthz", {"ok": True}
            else:
                scheme, _, token = self.headers.get("Authorization", "").partition(" ")
                member = store.authenticate(token.strip()) if scheme.lower() == "bearer" else None
                if not member:
                    raise HttpError(401, "missing or invalid token")
                match = re.fullmatch(r"/v1/projects/([\w-]{1,40})/(\w+)(?:/(\w+))?(?:/(\w+))?", url.path)
                if not match:
                    raise HttpError(404, "not found")
                project, *rest = match.groups()
                access = store.access(project, member)
                if not access:
                    raise HttpError(403, "no access to this project")
                route = f"{project}/{rest[0]}"
                data = self.dispatch(store, project, member, access, rest, query)
                status = 200
        except HttpError as e:
            status, data = e.status, {"error": str(e)}
        except policy.PolicyError as e:
            status, data = 422, {"error": str(e)}
        except Exception as e:  # never leak content through tracebacks
            log.error("internal error: %s", type(e).__name__)
            status, data = 500, {"error": "internal error"}
        finally:
            store.close()
        log.info("%s %s member=%s status=%s", self.command, route, member or "-", status)
        self.reply(status, data)

    do_GET = do_POST = do_DELETE = handle_any

    def dispatch(self, store, project, member, access, rest, query):
        kind, item, sub = rest
        method = self.command

        def need(right):
            if not access[right]:
                raise HttpError(403, "your access does not allow this")

        def found(value):
            if not value:
                raise HttpError(404, "not found")
            return value

        if (method, kind, item) == ("GET", "me", None):
            return {"member": member, "project": project, "can_publish": bool(access["can_publish"]),
                    "can_read": bool(access["can_read"])}
        if (method, kind, item) == ("POST", "snapshots", None):
            need("can_publish")
            return store.publish(project, member, parse_snapshot(self.body()), self.server.keep)
        if method == "DELETE" and kind == "snapshots" and item and not sub:
            need("can_publish")
            return {"deleted": found(store.delete_snapshot(project, item, member))}
        need("can_read")
        if method == "GET" and kind == "snapshots" and not item:
            limit = query.get("limit", "10")
            if not re.fullmatch(r"[1-9]\d?", limit):
                raise HttpError(400, "limit must be 1-99")
            return {"snapshots": store.list_snapshots(project, query.get("author"), query.get("branch"),
                                                      int(limit)),
                    "open_requests": store.open_requests(project)}
        if method == "GET" and kind == "snapshots" and not sub:
            return found(store.get_snapshot(project, item))
        if method == "GET" and kind == "snapshots" and sub == "file":
            return found(store.get_file(project, item, policy.clean_path(query.get("path"))))
        if (method, kind, item) == ("POST", "requests", None):
            body = self.body()
            message = text(body.get("message"), "message", 4000)
            if policy.find_secret(message):
                raise policy.PolicyError("message: possible secret")
            return store.create_request(project, member, message,
                                        text(body.get("recipient"), "recipient", 40, False),
                                        text(body.get("snapshot_id"), "snapshot_id", 40, False))
        if method == "POST" and kind == "requests" and item and item.isdecimal() and sub == "close":
            return {"closed": found(store.close_request(project, int(item[:15])))}
        raise HttpError(404, "not found")


class HubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, db_path, keep=50):
        self.db_path, self.keep = str(db_path), keep
        Store(self.db_path).close()  # create schema up front
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        log.info("connection error")


def serve(host, port, db_path, keep):
    if host not in LOOPBACK and os.environ.get("GOMHUB_ALLOW_NONLOCAL_BIND") != "1":
        raise SystemExit("Refusing to listen beyond localhost: this server speaks plain HTTP. "
                         "Put HTTPS in front (see README), or set GOMHUB_ALLOW_NONLOCAL_BIND=1 "
                         "inside a container that is only reachable through a TLS proxy.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    server = HubServer((host, port), db_path, keep)
    log.info("listening on http://%s:%s", host, server.server_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
