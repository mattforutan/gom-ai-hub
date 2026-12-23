"""Collect approved files and publish them as a snapshot."""
import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import config, policy
from .client import HubError
from .store import now

STATUS_FILE = ".gomhub-status.md"
EXCERPT_CHARS = 500


def git(root, *args):
    env = os.environ | {"GIT_LITERAL_PATHSPECS": "1", "GIT_OPTIONAL_LOCKS": "0"}
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env, timeout=15)
    if done.returncode:
        raise HubError(f"git {args[0]} failed in the project folder")
    return done.stdout.decode("utf-8", "surrogateescape")


def read_file(root, path):
    """Return file text; raise PolicyError for symlinks, special, large or binary files."""
    full = Path(root, path)
    if full.resolve() != Path(root).resolve() / path:
        raise policy.PolicyError("symlink")
    fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise policy.PolicyError("not a regular file")
        data = f.read(policy.MAX_FILE_BYTES + 1)
    if len(data) > policy.MAX_FILE_BYTES:
        raise policy.PolicyError(f"too large (limit {policy.MAX_FILE_BYTES} bytes)")
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        content = "\0"
    if "\0" in content:
        raise policy.PolicyError("binary")
    return content


def collect(root, scope):
    """Return (files, skipped). Only git-visible files inside the approved scope are read."""
    root = Path(root).resolve()
    if not scope:
        raise policy.PolicyError("nothing approved yet; run 'gomhub allow PATH'")
    for entry in scope:
        policy.clean_path(entry)
    listed = sorted(set(git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                            "--", *scope).split("\0")) - {""})
    status = {}
    fields = iter(git(root, "status", "--porcelain=v1", "-z", "--no-renames",
                      "--untracked-files=all", "--", *scope).split("\0"))
    for field in fields:
        if field:
            status[field[3:]] = "untracked" if field[:2] == "??" else "modified"
    files, skipped = [], []
    for path in listed:
        try:
            policy.clean_path(path)
            reason = policy.denied(path)
            if not reason and path.endswith(".meta") and path not in scope:
                reason = "Unity .meta (approve it by name to include)"
            if reason:
                raise policy.PolicyError(reason)
            content = read_file(root, path)
        except FileNotFoundError:
            skipped.append((path, "deleted locally"))
        except (policy.PolicyError, OSError) as e:
            skipped.append((path, str(e) if isinstance(e, policy.PolicyError) else "unreadable"))
        else:
            files.append({"path": path, "content": content, "sha256": policy.sha256(content),
                          "git_status": status.get(path, "committed")})
            if len(files) > policy.MAX_FILES:
                raise policy.PolicyError(f"more than {policy.MAX_FILES} files approved; narrow the scope")
    return files, skipped


def pick_summary(root, conf, state, response):
    """Return (summary, source, status_mtime). A stale status note is never reused."""
    path, mtime = Path(root, STATUS_FILE), state.get("status_mtime")
    text, source = None, "none"
    try:
        current = path.stat().st_mtime_ns
        if current != mtime:
            text = read_file(root, STATUS_FILE).strip()[:policy.MAX_SUMMARY_CHARS]
            source, mtime = "status_file", current
    except (OSError, policy.PolicyError):
        pass
    if not text and conf.get("share_excerpt") and isinstance(response, str):
        text, source = response.strip()[:EXCERPT_CHARS], "response_excerpt"
    if not text or policy.find_secret(text):
        text, source = None, "none"
    return text, source, mtime


@contextmanager
def lock(root):
    """Yield False if another publish is running. The OS releases the lock if we crash."""
    with open(config.state_path(root, ".lock"), "a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def publish(root, response=None):
    """Publish once and return a short human-readable result. Raises HubError/PolicyError."""
    root = Path(root).resolve()
    conf = config.load(root)
    if not conf.get("enabled"):
        return "paused: nothing was shared (run 'gomhub enable' to share)"
    with lock(root) as acquired:
        if not acquired:
            return "skipped: another publish is still running"
        state = config.load_state(root)
        try:
            files, skipped = collect(root, conf["allow"])
            policy.check_files(files, conf["allow"])
            branch = git(root, "branch", "--show-current").strip() or "(detached)"
            base = git(root, "rev-parse", "HEAD").strip()
            digest = policy.content_hash(branch, base, [(f["path"], f["sha256"]) for f in files])
            summary, source, mtime = pick_summary(root, conf, state, response)
            if state.get("content_hash") == digest and source != "status_file":
                state.pop("last_error", None)
                config.write_json(config.state_path(root), state)
                return f"unchanged: {state['snapshot_id']} is still current"
            result = config.hub(conf, timeout=8).publish({
                "branch": branch, "base_commit": base, "captured_at": now(), "scope": conf["allow"],
                "files": files, "summary": summary, "summary_source": source})
        except Exception as e:
            message = str(e) if isinstance(e, (HubError, policy.PolicyError)) else type(e).__name__
            state["last_error"] = {"at": now(), "message": message}
            config.write_json(config.state_path(root), state)
            raise HubError(message) from None
        config.write_json(config.state_path(root), {
            "content_hash": digest, "snapshot_id": result["id"], "published_at": now(),
            "status_mtime": mtime})
        verb = "published" if result["created"] else "already on hub"
        return f"{verb}: {result['id']} ({len(files)} files, {len(skipped)} skipped)"


def hook(root):
    """Claude Code Stop hook. Must never block Claude, whatever happens."""
    try:
        root = Path(root).resolve()
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
        if payload.get("hook_event_name", "Stop") != "Stop":
            return
        # The hook is in user settings, so ignore sessions outside this project.
        places = [payload.get("cwd"), os.environ.get("CLAUDE_PROJECT_DIR")]
        if not any(p and Path(p).resolve().is_relative_to(root) for p in places):
            return
        publish(root, payload.get("last_assistant_message"))
    except Exception as e:
        message = str(e) if isinstance(e, (HubError, policy.PolicyError)) else type(e).__name__
        print(json.dumps({"systemMessage": f"GOM hub: not shared - {message}"}))
