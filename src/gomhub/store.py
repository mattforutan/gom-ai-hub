"""SQLite persistence. One Store per request/thread."""
import difflib
import hashlib
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS members(
  name TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS access(
  project TEXT NOT NULL, member TEXT NOT NULL REFERENCES members(name),
  can_publish INTEGER NOT NULL, can_read INTEGER NOT NULL, PRIMARY KEY(project, member));
CREATE TABLE IF NOT EXISTS snapshots(
  version INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
  project TEXT NOT NULL, author TEXT NOT NULL, branch TEXT NOT NULL, base_commit TEXT NOT NULL,
  content_hash TEXT NOT NULL, captured_at TEXT, created_at TEXT NOT NULL,
  summary TEXT, summary_source TEXT NOT NULL, scope TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS snap_idx ON snapshots(project, author, version);
CREATE TABLE IF NOT EXISTS blobs(sha256 TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(
  version INTEGER NOT NULL REFERENCES snapshots(version) ON DELETE CASCADE,
  path TEXT NOT NULL, sha256 TEXT NOT NULL REFERENCES blobs(sha256), git_status TEXT NOT NULL,
  PRIMARY KEY(version, path));
CREATE INDEX IF NOT EXISTS files_sha ON files(sha256);
CREATE TABLE IF NOT EXISTS requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, author TEXT NOT NULL,
  recipient TEXT, snapshot_id TEXT, message TEXT NOT NULL, created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open');
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path):
        if not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "foreign_keys=ON", "secure_delete=ON"):
            self.db.execute("PRAGMA " + pragma)
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # --- members -------------------------------------------------------
    def add_member(self, name, project, can_publish=True, can_read=True):
        """Grant access. Returns a new token, or None if the member already had one."""
        token = None
        with self.tx():
            if not self.db.execute("SELECT 1 FROM members WHERE name=?", (name,)).fetchone():
                token = "gomh_" + secrets.token_urlsafe(32)
                self.db.execute("INSERT INTO members(name, token_hash) VALUES(?,?)",
                                (name, hash_token(token)))
            self.db.execute("INSERT OR REPLACE INTO access VALUES(?,?,?,?)",
                            (project, name, int(can_publish), int(can_read)))
        return token

    def rotate(self, name):
        token = "gomh_" + secrets.token_urlsafe(32)
        done = self.db.execute("UPDATE members SET token_hash=?, revoked=0 WHERE name=?",
                               (hash_token(token), name)).rowcount
        return token if done else None

    def revoke(self, name):
        return bool(self.db.execute("UPDATE members SET revoked=1 WHERE name=?", (name,)).rowcount)

    def members(self):
        return [dict(r) for r in self.db.execute(
            "SELECT m.name, m.revoked, a.project, a.can_publish, a.can_read "
            "FROM members m LEFT JOIN access a ON a.member=m.name ORDER BY m.name")]

    def authenticate(self, token):
        row = self.db.execute("SELECT name FROM members WHERE token_hash=? AND revoked=0",
                              (hash_token(token),)).fetchone()
        return row and row["name"]

    def access(self, project, member):
        return self.db.execute("SELECT * FROM access WHERE project=? AND member=?",
                               (project, member)).fetchone()

    # --- snapshots -----------------------------------------------------
    def publish(self, project, author, snap, keep):
        """Store a validated snapshot; identical content returns the existing one."""
        files = [(f["path"], policy.sha256(f["content"]), f["git_status"], f["content"])
                 for f in snap["files"]]
        digest = policy.content_hash(snap["branch"], snap["base_commit"], [f[:2] for f in files])
        with self.tx():
            last = self.db.execute(
                "SELECT version, id, content_hash FROM snapshots WHERE project=? AND author=? "
                "ORDER BY version DESC LIMIT 1", (project, author)).fetchone()
            if last and last["content_hash"] == digest:
                if snap["summary"]:  # a late status note annotates the same content
                    self.db.execute("UPDATE snapshots SET summary=?, summary_source=? WHERE version=?",
                                    (snap["summary"], snap["summary_source"], last["version"]))
                return {"id": last["id"], "version": last["version"], "created": False}
            snap_id = "snap_" + secrets.token_hex(8)
            version = self.db.execute(
                "INSERT INTO snapshots(id,project,author,branch,base_commit,content_hash,captured_at,"
                "created_at,summary,summary_source,scope) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (snap_id, project, author, snap["branch"], snap["base_commit"], digest,
                 snap["captured_at"], now(), snap["summary"], snap["summary_source"],
                 "\n".join(snap["scope"]))).lastrowid
            for path, sha, status, content in files:
                self.db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)", (sha, content))
                self.db.execute("INSERT INTO files VALUES(?,?,?,?)", (version, path, sha, status))
            self.db.execute(
                "DELETE FROM snapshots WHERE project=? AND author=? AND version NOT IN ("
                "SELECT version FROM snapshots WHERE project=? AND author=? "
                "ORDER BY version DESC LIMIT ?)", (project, author, project, author, max(keep, 1)))
            self._collect_blobs()
        return {"id": snap_id, "version": version, "created": True}

    def _collect_blobs(self):
        self.db.execute("DELETE FROM blobs WHERE NOT EXISTS "
                        "(SELECT 1 FROM files WHERE files.sha256=blobs.sha256)")

    def _files(self, version):
        return {r["path"]: r for r in self.db.execute(
            "SELECT path, sha256, git_status FROM files WHERE version=? ORDER BY path", (version,))}

    def _previous(self, row):
        return self.db.execute(
            "SELECT version, id FROM snapshots WHERE project=? AND author=? AND branch=? AND version<? "
            "ORDER BY version DESC LIMIT 1",
            (row["project"], row["author"], row["branch"], row["version"])).fetchone()

    def _describe(self, row):
        """Metadata plus what changed since the author's previous snapshot of this branch."""
        new, prev = self._files(row["version"]), self._previous(row)
        old = self._files(prev["version"]) if prev else {}
        changes = [] if not prev else [
            {"path": p, "change": "added" if p not in old else "removed" if p not in new else "modified"}
            for p in sorted(new.keys() | old.keys())
            if p not in old or p not in new or old[p]["sha256"] != new[p]["sha256"]]
        info = {k: row[k] for k in ("id", "version", "author", "branch", "base_commit",
                                    "captured_at", "created_at", "summary", "summary_source")}
        info |= {"state": "unfinished", "file_count": len(new),
                 "uncommitted": [p for p, f in new.items() if f["git_status"] != "committed"],
                 "previous_snapshot": prev and prev["id"], "changes_since_previous": changes}
        return info, new, old

    def list_snapshots(self, project, author=None, branch=None, limit=10):
        rows = self.db.execute(
            "SELECT * FROM snapshots WHERE project=? AND (? IS NULL OR author=?) "
            "AND (? IS NULL OR branch=?) ORDER BY version DESC LIMIT ?",
            (project, author, author, branch, branch, limit)).fetchall()
        return [self._describe(r)[0] for r in rows]

    def _snapshot(self, project, snap_id):
        return self.db.execute("SELECT * FROM snapshots WHERE project=? AND id=?",
                               (project, snap_id)).fetchone()

    def _content(self, sha):
        return self.db.execute("SELECT content FROM blobs WHERE sha256=?", (sha,)).fetchone()[0]

    def get_snapshot(self, project, snap_id, max_diff_chars=30000):
        row = self._snapshot(project, snap_id)
        if not row:
            return None
        info, new, old = self._describe(row)
        budget = max_diff_chars
        for change in info["changes_since_previous"]:
            path = change["path"]
            a = self._content(old[path]["sha256"]) if path in old else ""
            b = self._content(new[path]["sha256"]) if path in new else ""
            # Wholly added/removed files need no diff: get_file has the full content.
            if change["change"] != "modified":
                continue
            diff = "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(),
                                                  "previous/" + path, "current/" + path, lineterm=""))
            if len(diff) > budget:
                change["diff_omitted"] = "too large; use get_file"
            else:
                change["diff"] = diff
                budget -= len(diff)
        info["scope"] = row["scope"].split("\n")
        info["files"] = [{"path": p, "sha256": f["sha256"], "git_status": f["git_status"]}
                         for p, f in new.items()]
        return info

    def get_file(self, project, snap_id, path):
        row = self.db.execute(
            "SELECT f.path, f.sha256, f.git_status, b.content, s.author, s.branch, s.created_at "
            "FROM files f JOIN snapshots s USING(version) JOIN blobs b ON b.sha256=f.sha256 "
            "WHERE s.project=? AND s.id=? AND f.path=?", (project, snap_id, path)).fetchone()
        return row and dict(row) | {"snapshot_id": snap_id, "state": "unfinished"}

    def delete_snapshot(self, project, snap_id, author):
        with self.tx():
            done = self.db.execute("DELETE FROM snapshots WHERE project=? AND id=? AND author=?",
                                   (project, snap_id, author)).rowcount
            self._collect_blobs()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return bool(done)

    def purge(self, project, days):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.tx():
            snaps = self.db.execute("DELETE FROM snapshots WHERE project=? AND created_at<=?",
                                    (project, cutoff)).rowcount
            reqs = self.db.execute("DELETE FROM requests WHERE project=? AND created_at<=?",
                                   (project, cutoff)).rowcount
            self._collect_blobs()
        self.db.execute("VACUUM")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return snaps, reqs

    # --- requests ------------------------------------------------------
    def create_request(self, project, author, message, recipient=None, snapshot_id=None):
        if recipient and not self.access(project, recipient):
            raise policy.PolicyError("recipient is not a member of this project")
        if snapshot_id and not self._snapshot(project, snapshot_id):
            raise policy.PolicyError("unknown snapshot")
        rid = self.db.execute(
            "INSERT INTO requests(project,author,recipient,snapshot_id,message,created_at) "
            "VALUES(?,?,?,?,?,?)", (project, author, recipient, snapshot_id, message, now())).lastrowid
        return {"id": rid, "status": "open"}

    def open_requests(self, project):
        return [dict(r) for r in self.db.execute(
            "SELECT id,author,recipient,snapshot_id,message,created_at,status FROM requests "
            "WHERE project=? AND status='open' ORDER BY id DESC LIMIT 50", (project,))]

    def close_request(self, project, rid):
        return bool(self.db.execute("UPDATE requests SET status='closed' WHERE project=? AND id=?",
                                    (project, rid)).rowcount)
