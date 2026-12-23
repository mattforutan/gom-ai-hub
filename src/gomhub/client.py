"""HTTP client used by the publisher, CLI and MCP adapter."""
import json
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit

from .server import LOOPBACK


class HubError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # a redirect would forward the token elsewhere
        return None


def check_url(url):
    parts = urlsplit(url)
    local = parts.hostname in LOOPBACK
    if parts.username or not parts.hostname or not (
            parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise HubError("hub URL must be https:// (http:// is only allowed for localhost)")
    return url.rstrip("/"), local


class Hub:
    def __init__(self, url, project, token, timeout=10):
        self.url, local = check_url(url)
        self.project, self.token, self.timeout = project, token, timeout
        handlers = [_NoRedirect()] + ([urllib.request.ProxyHandler({})] if local else [])
        self.opener = urllib.request.build_opener(*handlers)

    def call(self, method, endpoint, body=None, **query):
        query = {k: v for k, v in query.items() if v is not None}
        url = f"{self.url}/v1/projects/{quote(self.project, safe='')}/{endpoint}"
        if query:
            url += "?" + urlencode(query)
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                message = json.load(e)["error"]
            except Exception:
                message = "unexpected response"
            raise HubError(f"hub refused ({e.code}): {message}") from None
        except (OSError, ValueError) as e:
            raise HubError(f"hub unreachable ({type(e).__name__})") from None

    def me(self):
        return self.call("GET", "me")

    def publish(self, snapshot):
        return self.call("POST", "snapshots", snapshot)

    def list_updates(self, author=None, branch=None, limit=10):
        return self.call("GET", "snapshots", author=author, branch=branch, limit=limit)

    def get_snapshot(self, snapshot_id):
        return self.call("GET", f"snapshots/{quote(snapshot_id, safe='')}")

    def get_file(self, snapshot_id, path):
        return self.call("GET", f"snapshots/{quote(snapshot_id, safe='')}/file", path=path)

    def delete_snapshot(self, snapshot_id):
        return self.call("DELETE", f"snapshots/{quote(snapshot_id, safe='')}")

    def create_request(self, message, recipient=None, snapshot_id=None):
        return self.call("POST", "requests", {
            "message": message, "recipient": recipient, "snapshot_id": snapshot_id})

    def close_request(self, request_id):
        return self.call("POST", f"requests/{int(request_id)}/close", {})
