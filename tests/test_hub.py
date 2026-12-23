"""Acceptance tests from the handoff (section 7), using real git, HTTP, hook and MCP processes."""
import asyncio
import http.client
import json
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from gomhub import config, install, policy, publisher
from gomhub.client import Hub, HubError, check_url
from gomhub.mcp_server import build
from gomhub.server import HubServer
from gomhub.store import Store

BIN = str(Path(sys.executable).parent / "gomhub")
FAKE_SECRET = "ghp_" + "a1B2" * 9


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def make_repo(path):
    path.mkdir()
    sh(path, "git", "init", "-qb", "feature/mobile")
    (path / "src").mkdir()
    (path / "src/a.cs").write_text("class A {}\n")
    (path / "private.cs").write_text("class Private {}\n")
    sh(path, "git", "add", ".")
    sh(path, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
    return path.resolve()


class World:
    """One running hub, author 'alice' with a repo, reader 'bob' with another."""

    def __init__(self, tmp, monkeypatch):
        monkeypatch.delenv("GOMHUB_TOKEN", raising=False)
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        monkeypatch.setenv("GOMHUB_HOME", str(tmp / "home"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp / "claude"))
        self.db = tmp / "hub.db"
        store = Store(self.db)
        self.tokens = {n: store.add_member(n, "gom") for n in ("alice", "bob")}
        self.tokens["writer"] = store.add_member("writer", "gom", can_read=False)
        self.tokens["reader"] = store.add_member("reader", "gom", can_publish=False)
        self.tokens["outsider"] = store.add_member("outsider", "other")
        self.store = store
        self.server = HubServer(("127.0.0.1", 0), self.db, keep=50)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.root, self.bob_root = make_repo(tmp / "alice repo"), make_repo(tmp / "bob")
        self.configure(self.root, "alice", ["src"])
        self.configure(self.bob_root, "bob", [])

    def configure(self, root, name, allow, **extra):
        config.save(root, {"url": self.url, "project": "gom", "token": self.tokens[name],
                           "allow": allow, "enabled": True, "share_excerpt": False} | extra)

    def hub(self, name):
        return Hub(self.url, "gom", self.tokens[name])

    def tool(self, name, **args):
        async def go():
            async with Client(build(self.bob_root)) as client:
                return await client.call_tool(name, args)
        result = asyncio.run(go())
        assert not result.is_error, result.content
        return json.loads(result.content[0].text)

    def snap(self, **over):
        content = over.pop("content", "x\n")
        path = over.pop("path", "src/a.cs")
        return {"branch": "b", "base_commit": "c", "captured_at": None, "scope": ["src"],
                "summary": None, "summary_source": "none",
                "files": [{"path": path, "content": content, "sha256": policy.sha256(content),
                           "git_status": "modified"}]} | over

    def hook(self, payload=None, **env):
        payload = {"hook_event_name": "Stop", "cwd": str(self.root)} | (payload or {})
        return subprocess.run([BIN, "hook", "--root", str(self.root)], input=json.dumps(payload),
                              capture_output=True, text=True, env=os.environ | env, timeout=30)


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    yield world
    world.server.shutdown()
    world.server.server_close()
    world.store.close()


# 1 + 2: share uncommitted work, versions, dedupe -------------------------------
def test_uncommitted_file_reaches_teammate_through_mcp_tools(w):
    before = datetime.now(timezone.utc)
    (w.root / "src/new.cs").write_text("// ünfinished\r\nclass New {}\n", newline="")
    (w.root / ".gomhub-status.md").write_text("Added New; not wired up yet.")
    assert publisher.publish(w.root).startswith("published")

    listing = w.tool("list_updates")
    [update] = listing["snapshots"]
    assert "UNTRUSTED" in listing["notice"]
    assert (update["author"], update["branch"], update["state"]) == ("alice", "feature/mobile", "unfinished")
    assert update["base_commit"] == sh(w.root, "git", "rev-parse", "HEAD").strip()
    assert (update["summary"], update["summary_source"]) == ("Added New; not wired up yet.", "status_file")
    assert update["uncommitted"] == ["src/new.cs"]
    for key in ("captured_at", "created_at"):
        assert abs((datetime.fromisoformat(update[key]) - before).total_seconds()) < 30
    got = w.tool("get_file", snapshot_id=update["id"], path="src/new.cs")
    assert got["content"] == "// ünfinished\r\nclass New {}\n"
    assert got["sha256"] == policy.sha256(got["content"])
    assert "private.cs" not in json.dumps(w.tool("get_snapshot", snapshot_id=update["id"]))


def test_versions_and_deduplication(w):
    publisher.publish(w.root)
    assert publisher.publish(w.root).startswith("unchanged")
    config.state_path(w.root).unlink()  # even without local state, the server deduplicates
    assert publisher.publish(w.root).startswith("already on hub")
    (w.root / "src/a.cs").write_text("class A { int hp; }\n")
    publisher.publish(w.root)

    new, old = w.tool("list_updates")["snapshots"]
    assert new["version"] > old["version"] and new["previous_snapshot"] == old["id"]
    [change] = w.tool("get_snapshot", snapshot_id=new["id"])["changes_since_previous"]
    assert "+class A { int hp; }" in change["diff"] and "-class A {}" in change["diff"]
    assert w.tool("get_file", snapshot_id=old["id"], path="src/a.cs")["content"] == "class A {}\n"


def test_missing_and_stale_summaries_are_not_invented(w):
    note = w.root / ".gomhub-status.md"
    publisher.publish(w.root)
    assert w.tool("list_updates")["snapshots"][0]["summary"] is None
    note.write_text("Late note")  # annotates the same content, no duplicate
    publisher.publish(w.root)
    [only] = w.tool("list_updates")["snapshots"]
    assert only["summary"] == "Late note"
    (w.root / "src/a.cs").write_text("changed\n")  # note was not updated
    publisher.publish(w.root)
    assert w.tool("list_updates")["snapshots"][0]["summary"] is None


def test_response_excerpt_is_opt_in_and_bounded(w):
    w.hook({"last_assistant_message": "z" * 900})
    assert w.tool("list_updates")["snapshots"][0]["summary"] is None
    w.configure(w.root, "alice", ["src"], share_excerpt=True)
    (w.root / "src/a.cs").write_text("2\n")
    w.hook({"last_assistant_message": "z" * 900})
    assert w.tool("list_updates")["snapshots"][0]["summary"] == "z" * 500


# 3: guardrails -----------------------------------------------------------------
def raw(w, method, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", w.server.server_port, timeout=5)
    conn.request(method, path, headers=headers)
    return conn.getresponse().status


def test_access_control(w):
    path = "/v1/projects/gom/snapshots"
    assert raw(w, "GET", path, {}) == 401
    assert raw(w, "GET", path, {"Authorization": "Bearer nope"}) == 401
    with pytest.raises(HubError, match="403"):
        w.hub("outsider").list_updates()
    with pytest.raises(HubError, match="403"):
        w.hub("writer").list_updates()
    with pytest.raises(HubError, match="403"):
        w.hub("reader").publish(w.snap())
    snap_id = w.hub("alice").publish(w.snap())["id"]
    with pytest.raises(HubError, match="404"):
        w.hub("bob").delete_snapshot(snap_id)
    w.store.revoke("bob")
    with pytest.raises(HubError, match="401"):
        w.hub("bob").list_updates()
    token = w.store.rotate("alice")
    with pytest.raises(HubError, match="401"):
        w.hub("alice").list_updates()
    assert Hub(w.url, "gom", token).list_updates()["snapshots"]
    assert token.encode() not in w.db.read_bytes()


@pytest.mark.parametrize("change, error", [
    ({"path": "other/a.cs"}, "outside the approved scope"),
    ({"path": "src/../private.cs"}, "without '.' or '..'"),
    ({"path": "/etc/passwd"}, "relative"),
    ({"path": "src/.env"}, "denied"),
    ({"path": "src/.GIT/config"}, "denied"),
    ({"path": "src/node_modules/x.js"}, "denied"),
    ({"content": "x" * (policy.MAX_FILE_BYTES + 1)}, "too large"),
    ({"content": f'x = "{FAKE_SECRET}"'}, "GitHub token at line 1"),
    ({"summary": FAKE_SECRET, "summary_source": "status_file"}, "summary: possible secret"),
])
def test_server_rejects_even_if_client_does_not(w, change, error):
    with pytest.raises(HubError) as e:
        w.hub("alice").publish(w.snap(**change))
    assert error in str(e.value) and FAKE_SECRET not in str(e.value)
    assert not w.hub("bob").list_updates()["snapshots"]


def test_server_rejects_oversized_body_and_tampered_hash(w):
    headers = {"Authorization": "Bearer " + w.tokens["alice"],
               "Content-Length": str(policy.MAX_BODY_BYTES + 1)}
    assert raw(w, "POST", "/v1/projects/gom/snapshots", headers) == 413
    bad = w.snap()
    bad["files"][0]["sha256"] = "0" * 64
    with pytest.raises(HubError, match="hash mismatch"):
        w.hub("alice").publish(bad)


def test_collector_never_reads_denied_ignored_or_linked_files(w, tmp_path):
    (tmp_path / "outside.txt").write_text("outside")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir/x.txt").write_text("outside")
    src = w.root / "src"
    (src / "link.txt").symlink_to(tmp_path / "outside.txt")
    (src / "inner.txt").symlink_to(w.root / "private.cs")
    (src / "dirlink").symlink_to(tmp_path / "outdir")
    (src / ".env.local").write_text("A=1")
    (src / "ignored.txt").write_text("i")
    (src / "blob.dat").write_bytes(b"\0\xff")
    (src / "a.cs.meta").write_text("guid")
    (w.root / ".gitignore").write_text("ignored.txt\n")
    files, skipped = publisher.collect(w.root, ["src"])
    assert [f["path"] for f in files] == ["src/a.cs"]
    reasons = dict(skipped)
    assert reasons["src/link.txt"] == reasons["src/inner.txt"] == reasons["src/dirlink"] == "symlink"
    assert reasons["src/blob.dat"] == "binary"
    for bad in ("../bob", "/etc", ".", "src/../private.cs", "C:/x", "a\\b"):
        with pytest.raises(policy.PolicyError):
            publisher.collect(w.root, [bad])
    # even an approved path "through" a link yields nothing
    try:
        assert publisher.collect(w.root, ["src/dirlink/x.txt"])[0] == []
    except HubError:
        pass


def test_secret_blocks_publish_keeps_last_good_and_stays_out_of_logs(w, caplog):
    caplog.set_level(logging.DEBUG)
    publisher.publish(w.root)
    good = config.load_state(w.root)["snapshot_id"]
    (w.root / "src/a.cs").write_text(f'\nvar t = "{FAKE_SECRET}";\n')
    result = w.hook()
    assert result.returncode == 0 and "src/a.cs: possible GitHub token at line 2" in result.stdout
    with pytest.raises(HubError):
        w.hub("alice").publish(w.snap(content=FAKE_SECRET))
    w.hub("bob").get_file(good, "src/a.cs")
    state = config.load_state(w.root)
    assert state["snapshot_id"] == good and "GitHub token" in state["last_error"]["message"]
    assert [s["id"] for s in w.hub("bob").list_updates()["snapshots"]] == [good]
    everything = caplog.text + result.stdout + result.stderr + json.dumps(state)
    assert "member=alice status=422" in caplog.text
    for secret in (FAKE_SECRET, *w.tokens.values(), "class A"):
        assert secret not in everything


@pytest.mark.parametrize("text", [
    "-----BEGIN RSA PRIVATE KEY-----", "AKIA" + "ABCDEFGH12345678", 'password = "hunter2hunter2"',
    '"developerSecretKey": "ABCDEFGHIJKLMNOP"', "API_KEY=abcdefghijklmnop1234",
    "postgres://user:hunter22@db/x"])
def test_secret_patterns(text):
    assert policy.find_secret(text)


@pytest.mark.parametrize("text", [
    "var token = GetToken();", 'password = Environment.Get("DB_PASSWORD")', "https://example.com/a:b",
    "public string apiKey;", 'token = "";'])
def test_ordinary_code_is_not_flagged(text):
    assert policy.find_secret(text) is None


def test_pause_lock_retention_and_deletion(w):
    w.configure(w.root, "alice", ["src"], enabled=False)
    assert publisher.publish(w.root).startswith("paused")
    w.configure(w.root, "alice", ["src"])
    with publisher.lock(w.root) as got:
        assert got and publisher.publish(w.root).startswith("skipped")
    w.server.keep = 2
    ids = [w.hub("alice").publish(w.snap(content=f"v{i}"))["id"] for i in range(3)]
    assert [s["id"] for s in w.hub("bob").list_updates()["snapshots"]] == ids[:0:-1]
    w.hub("alice").delete_snapshot(ids[2])
    assert w.store.purge("gom", 0)[0] == 1
    assert w.store.db.execute("SELECT count(*) FROM blobs").fetchone()[0] == 0


def test_token_is_never_sent_over_plain_http():
    for url in ("http://hub.example.com", "ftp://localhost", "http://localhost@evil.example"):
        with pytest.raises(HubError):
            check_url(url)
    check_url("https://hub.example.com")


# 4: hook and MCP ---------------------------------------------------------------
def test_hook_publishes_and_never_blocks(w):
    result = w.hook()
    assert (result.returncode, result.stdout) == (0, "")
    assert len(w.tool("list_updates")["snapshots"]) == 1
    (w.root / "src/a.cs").write_text("other session\n")
    w.hook({"cwd": str(w.bob_root)})  # a different project: ignored
    assert len(w.tool("list_updates")["snapshots"]) == 1
    w.configure(w.root, "alice", ["src"], url="http://127.0.0.1:1")  # offline
    result = w.hook()
    assert result.returncode == 0
    assert "hub unreachable" in json.loads(result.stdout)["systemMessage"]
    bad = subprocess.run([BIN, "hook", "--root", str(w.root)], input="not json",
                         capture_output=True, text=True)
    assert bad.returncode == 0 and "decision" not in bad.stdout


def test_mcp_over_stdio(w):
    snap_id = w.hub("alice").publish(w.snap(content="1\n2\n3\n"))["id"]

    async def go():
        params = StdioServerParameters(command=BIN, args=["mcp", "--root", str(w.bob_root)],
                                       env=dict(os.environ))
        async with Client(stdio_client(params)) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            page = await client.call_tool("get_file", {"snapshot_id": snap_id, "path": "src/a.cs",
                                                       "start_line": 2, "max_lines": 1})
            request = await client.call_tool("create_request", {"message": "Why?", "recipient": "alice",
                                                                "snapshot_id": snap_id})
            missing = await client.call_tool("get_snapshot", {"snapshot_id": "nope"})
            return tools, page, request, missing
    tools, page, request, missing = asyncio.run(go())
    assert tools == {"list_updates", "get_snapshot", "get_file", "create_request"}
    page = json.loads(page.content[0].text)
    assert (page["content"], page["total_lines"], page["truncated"]) == ("2\n", 3, True)
    assert not request.is_error
    assert missing.is_error and "404" in missing.content[0].text
    [req] = w.hub("alice").list_updates()["open_requests"]
    assert (req["author"], req["recipient"], req["message"]) == ("bob", "alice", "Why?")
    w.hub("alice").close_request(req["id"])
    assert not w.hub("alice").list_updates()["open_requests"]


# 5: installation leaves the project and other settings alone ----------------------
def test_connect_and_disconnect_preserve_everything_else(w, tmp_path):
    settings = tmp_path / "claude/settings.json"
    settings.parent.mkdir()
    original = {"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say hi"}]}]}}
    settings.write_text(json.dumps(original))
    fake = tmp_path / "bin"  # stand-in for the claude CLI
    fake.mkdir()
    (fake / "claude").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/calls"\n')
    (fake / "claude").chmod(0o755)
    env = os.environ | {"PATH": f"{fake}:{os.environ['PATH']}", "GOMHUB_TOKEN": w.tokens["alice"]}
    config.save(w.root, None)

    def run(*args):
        return subprocess.run([BIN, *args], cwd=w.root, env=env, capture_output=True, text=True)
    for _ in range(2):  # idempotent
        done = run("connect", "--root", ".", "--url", w.url, "--project", "gom")
        assert done.returncode == 0, done.stderr
        assert w.tokens["alice"] not in done.stdout + (tmp_path / "calls").read_text()
    stop = json.loads(settings.read_text())["hooks"]["Stop"]
    assert stop[0] == original["hooks"]["Stop"][0] and len(stop) == 2
    assert (config.home() / "config.json").stat().st_mode & 0o777 == 0o600
    assert "PAUSED" in run("status").stdout and run("enable").returncode == 1
    assert run("allow", ".env").returncode == 1 and run("allow", "../bob").returncode == 1
    assert run("allow", "src/").returncode == 0
    assert "src/a.cs" in run("preview").stdout and not w.hub("bob").list_updates()["snapshots"]
    assert run("enable").returncode == 0
    (w.root / ".gomhub-status.md").write_text("note")
    # run the exact installed command the way Claude Code does
    done = subprocess.run(["sh", "-c", stop[1]["hooks"][0]["command"]], env=env, text=True,
                          input=json.dumps({"hook_event_name": "Stop", "cwd": str(w.root)}))
    assert done.returncode == 0 and len(w.hub("bob").list_updates()["snapshots"]) == 1
    assert sh(w.root, "git", "status", "--porcelain") == ""
    assert run("disconnect").returncode == 0
    assert json.loads(settings.read_text()) == original
    assert str(w.root) not in config.all_roots()


def test_broken_settings_are_left_untouched(w, tmp_path):
    settings = tmp_path / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text("{ broken")
    with pytest.raises(HubError, match="nothing was changed"):
        install.edit_hook(w.root, True)
    assert settings.read_text() == "{ broken"
