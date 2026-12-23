"""Connect/disconnect Claude Code. Touches user-level settings only, never tracked project files."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, publisher
from .client import HubError

EXCLUDE_LINE = "/" + publisher.STATUS_FILE


def executable():
    return str(Path(sys.executable).parent / "gomhub")


def settings_path():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def _is_ours(handler, root):
    command = handler.get("command", "") if isinstance(handler, dict) else ""
    return "gomhub" in command and f" hook --root {shlex.quote(str(root))} " in command


def edit_hook(root, add):
    """Add or remove only our Stop hook, keeping every other setting."""
    path = settings_path()
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        settings = json.loads(old) if old.strip() else {}
        groups = settings.get("hooks", {}).get("Stop", [])
        kept = []
        for group in groups:
            handlers = [h for h in group["hooks"] if not _is_ours(h, root)]
            if handlers or not group["hooks"]:
                kept.append(group | {"hooks": handlers})
    except (ValueError, AttributeError, KeyError, TypeError):
        raise HubError(f"{path} has an unexpected format; nothing was changed") from None
    if add:
        command = f"{shlex.quote(executable())} hook --root {shlex.quote(str(root))} || true"
        kept.append({"hooks": [{"type": "command", "command": command, "timeout": 30}]})
    if kept == groups:
        return
    if kept:
        settings.setdefault("hooks", {})["Stop"] = kept
    else:
        del settings["hooks"]["Stop"]
        if not settings["hooks"]:
            del settings["hooks"]
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if old:
        mode = path.stat().st_mode & 0o777
        shutil.copy2(path, path.with_name("settings.json.gomhub-backup"))
    config.write_json(path, settings, mode)


def edit_exclude(root, add):
    """Hide the status note via .git/info/exclude, which is local and never committed."""
    path = Path(root, publisher.git(root, "rev-parse", "--git-path", "info/exclude").strip())
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    if add and EXCLUDE_LINE not in lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        gap = "\n" if text and not text.endswith("\n") else ""
        path.write_text(text + gap + EXCLUDE_LINE + "\n", encoding="utf-8")
    elif not add and EXCLUDE_LINE in lines:
        path.write_text("".join(l + "\n" for l in lines if l != EXCLUDE_LINE), encoding="utf-8")


def edit_mcp(root, add):
    """Register with Claude's local scope (~/.claude.json). Returns a manual command if that fails."""
    remove = ["claude", "mcp", "remove", "--scope", "local", "gom-hub"]
    command = remove if not add else ["claude", "mcp", "add", "--scope", "local", "gom-hub", "--",
                                      executable(), "mcp", "--root", str(root)]
    try:
        run = lambda c: subprocess.run(c, cwd=root, capture_output=True, timeout=60).returncode
        if add:
            run(remove)
        if run(command) == 0 or not add:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return f"cd {shlex.quote(str(root))} && {shlex.join(command)}"
