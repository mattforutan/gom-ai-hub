"""Rules about what may be shared. Used by the publisher AND re-checked by the server."""
import hashlib
import json
import re
from fnmatch import fnmatchcase

MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FILES = 200
MAX_SUMMARY_CHARS = 2000
MAX_BODY_BYTES = 5 * 1024 * 1024

# Matched case-insensitively against every path component.
DENIED_DIRS = {
    ".git", ".svn", ".hg", ".ssh", ".aws", ".gnupg", ".claude", ".gomhub",
    "node_modules", "pods", ".venv", "venv", "__pycache__", ".gradle",
    "build", "builds", "dist", "bin", "obj", "deriveddata",
}
# Unity output folders: only denied at the repository root.
DENIED_ROOT_DIRS = {"library", "temp", "logs", "usersettings", "memorycaptures", "recordings"}
DENIED_NAMES = (
    ".env", ".env.*", "*.env", ".envrc", "*.pem", "*.key", "*.p8", "*.p12", "*.pfx", "*.jks",
    "*.keystore", "*.mobileprovision", "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*",
    "credentials", "credentials.*", "secrets", "secrets.*", "*service-account*.json",
    "*service_account*.json", "google-services.json", "googleservice-info.plist",
    "local.settings.json", "githubconfig.asset", ".npmrc", ".netrc", ".pypirc",
    ".git-credentials", ".mcp.json", ".gomhub-status.md",
)

SECRET_RULES = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}|\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("Google key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("Slack token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}")),
    ("hub token", re.compile(r"\bgomh_[A-Za-z0-9_-]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("Azure key", re.compile(r"(?i)\b(?:AccountKey|SharedAccessKey)=[A-Za-z0-9+/=]{20,}")),
    ("URL credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@\"'{}<>]+:[^\s/@\"'{}<>]{4,}@")),
    ("hard-coded secret", re.compile(
        r"(?i)(?:password|passwd|secret|secret_?key|api_?key|access_?key|private_?key|token)"
        r"[\"']?\s*[:=]\s*@?[\"'][^\s\"'{}<>]{12,}[\"']")),
    ("hard-coded secret", re.compile(
        r"(?m)^\s*(?:export\s+)?[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)\s*=\s*[A-Za-z0-9_\-/+=]{16,}\s*$")),
]


class PolicyError(ValueError):
    """Content may not be shared. The message never contains file content."""


def clean_path(path):
    """Validate a repo-relative POSIX path and return it unchanged."""
    if not isinstance(path, str) or not path or len(path) > 500:
        raise PolicyError("invalid path")
    if "\\" in path or ":" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise PolicyError("invalid characters in path")
    if path.startswith(("/", "~")) or any(p in ("", ".", "..") for p in path.split("/")):
        raise PolicyError("path must be relative to the project, without '.' or '..'")
    return path


def denied(path):
    """Return a reason if this path is never shareable, else None."""
    parts = path.casefold().split("/")
    # Trailing dots/spaces are ignored by some filesystems, so ignore them here too.
    parts = [p.rstrip(". ") or p for p in parts]
    if parts[0] in DENIED_ROOT_DIRS or any(p in DENIED_DIRS for p in parts):
        return "denied folder"
    if any(fnmatchcase(p, pattern) for p in parts for pattern in DENIED_NAMES):
        return "denied file type (credentials)"
    return None


def in_scope(path, scope):
    return any(path == entry or path.startswith(entry + "/") for entry in scope)


def find_secret(text):
    """Return 'rule at line N', never the matched value."""
    for name, rule in SECRET_RULES:
        match = rule.search(text)
        if match:
            return f"{name} at line {text.count(chr(10), 0, match.start()) + 1}"
    return None


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash(branch, base_commit, files):
    """Identity of a snapshot. files: iterable of (path, sha256)."""
    return sha256(json.dumps([branch, base_commit, sorted(map(list, files))]))


def check_files(files, scope):
    """Validate the complete file list; raises PolicyError on the first problem."""
    if not files:
        raise PolicyError("no approved files to share")
    if len(files) > MAX_FILES:
        raise PolicyError(f"too many files ({len(files)}; limit {MAX_FILES})")
    total, seen = 0, set()
    for item in files:
        path, content = clean_path(item["path"]), item["content"]
        if path in seen:
            raise PolicyError(f"{path}: duplicate path")
        seen.add(path)
        reason = denied(path)
        if reason:
            raise PolicyError(f"{path}: {reason}")
        if not in_scope(path, scope):
            raise PolicyError(f"{path}: outside the approved scope")
        size = len(content.encode("utf-8"))
        total += size
        if size > MAX_FILE_BYTES:
            raise PolicyError(f"{path}: too large ({size} bytes; limit {MAX_FILE_BYTES})")
        if total > MAX_TOTAL_BYTES:
            raise PolicyError(f"snapshot too large (limit {MAX_TOTAL_BYTES} bytes)")
        found = find_secret(content)
        if found:
            raise PolicyError(f"{path}: possible {found}")
