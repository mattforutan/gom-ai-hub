"""gomhub command line."""
import argparse
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

from . import config, install, policy, publisher
from .client import Hub, HubError
from .server import NAME, serve
from .store import Store


def project_root(value):
    if value:
        return Path(value).resolve()
    here = Path.cwd().resolve()
    connected = [r for r in map(Path, config.all_roots()) if here.is_relative_to(r)]
    if not connected:
        raise HubError("run this inside a connected project, or pass --root /path/to/project")
    return max(connected, key=lambda r: len(r.parts))


def show_scope(root, conf):
    print(f"Project {conf['project']} at {root} - sharing is {'ON' if conf['enabled'] else 'PAUSED'}")
    print("Approved scope:", ", ".join(conf["allow"]) or "(nothing)")


def cmd_connect(a):
    root = Path(a.root).resolve()
    top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True).stdout.strip()
    if not top or Path(top).resolve() != root:
        raise HubError(f"{root} is not the top folder of a git repository")
    token = os.environ.get("GOMHUB_TOKEN") or getpass.getpass("Your hub token: ").strip()
    me = Hub(a.url, a.project, token).me()
    old = config.all_roots().get(str(root), {})
    same = (old.get("url"), old.get("project")) == (a.url, a.project)
    install.edit_hook(root, True)
    install.edit_exclude(root, True)
    config.save(root, {"url": a.url, "project": a.project, "token": token,
                       "allow": old.get("allow", []) if same else [],
                       "enabled": old.get("enabled", False) if same else False,
                       "share_excerpt": a.share_excerpt})
    config.state_path(root).unlink(missing_ok=True)
    manual = install.edit_mcp(root, True)
    print(f"Connected as {me['member']} (publish: {me['can_publish']}, read: {me['can_read']}).")
    if manual:
        print("Could not register the MCP server automatically. Run:\n  " + manual)
    show_scope(root, config.load(root))
    print("Next: gomhub allow PATH, gomhub preview, gomhub enable. Then restart Claude Code.")


def cmd_disconnect(a):
    root = project_root(a.root)
    install.edit_hook(root, False)
    if root.exists():
        install.edit_exclude(root, False)
        install.edit_mcp(root, False)
    config.save(root, None)
    for suffix in (".json", ".lock"):
        config.state_path(root, suffix).unlink(missing_ok=True)
    print("Disconnected. Snapshots already on the hub remain until deleted or purged.")


def cmd_allow(a):
    root = project_root(a.root)
    conf = config.load(root)
    for raw in a.paths:
        path = policy.clean_path(raw.rstrip("/"))
        reason = policy.denied(path)
        if a.command == "disallow":
            if path not in conf["allow"]:
                raise HubError(f"{path} is not in the approved scope")
            conf["allow"].remove(path)
        elif reason:
            raise HubError(f"{path}: {reason}")
        elif not Path(root, path).exists() or Path(root, path).resolve() != root / path:
            raise HubError(f"{path}: must be an existing file or folder in the project (no symlinks)")
        elif path not in conf["allow"]:
            conf["allow"].append(path)
    config.save(root, conf)
    show_scope(root, conf)


def cmd_preview(a):
    root = project_root(a.root)
    conf = config.load(root)
    show_scope(root, conf)
    files, skipped = publisher.collect(root, conf["allow"])
    for f in files:
        print(f"  share  {f['git_status']:<10} {len(f['content'].encode()):>8} B  {f['path']}")
    for path, reason in skipped:
        print(f"  skip   {path!r}: {reason}")
    policy.check_files(files, conf["allow"])
    print(f"OK: {len(files)} files would be shared, {len(skipped)} skipped. Nothing was uploaded.")


def cmd_toggle(a):
    root = project_root(a.root)
    conf = config.load(root)
    if a.command == "enable" and not conf["allow"]:
        raise HubError("nothing approved yet; run 'gomhub allow PATH' first")
    conf["enabled"] = a.command == "enable"
    config.save(root, conf)
    show_scope(root, conf)


def cmd_status(a):
    root = project_root(a.root)
    show_scope(root, config.load(root))
    state = config.load_state(root)
    print("Last published:", state.get("snapshot_id", "never"), state.get("published_at", ""))
    if state.get("last_error"):
        print("Last failure:", state["last_error"]["at"], state["last_error"]["message"])


def cmd_requests(a):
    client = config.hub(config.load(project_root(a.root)))
    if a.close:
        client.close_request(a.close)
        print(f"Closed request {a.close}")
        return
    requests = client.list_updates(limit=1)["open_requests"]
    for r in requests:
        # json.dumps escapes terminal control characters in teammate-written text
        print(f"#{r['id']} {r['author']} -> {r['recipient'] or 'anyone'}: {json.dumps(r['message'])}")
    if not requests:
        print("No open requests.")


def cmd_admin(a):
    store = Store(a.db)
    if a.action == "add":
        if not (NAME.fullmatch(a.name) and NAME.fullmatch(a.project)):
            raise HubError("use letters, digits, '-' and '_' for names")
        token = store.add_member(a.name, a.project, not a.no_publish, not a.no_read)
        print(token or f"Updated access for {a.name}; the existing token still works.")
    elif a.action == "rotate":
        token = store.rotate(a.name)
        if not token:
            raise HubError("unknown member")
        print(token)
    elif a.action == "revoke":
        if not store.revoke(a.name):
            raise HubError("unknown member")
        print(f"Revoked {a.name}")
    elif a.action == "list":
        for m in store.members():
            print(f"{m['name']}: project={m['project']} publish={m['can_publish']} read={m['can_read']}"
                  + (" REVOKED" if m["revoked"] else ""))
    else:
        print("Deleted %d snapshots and %d requests." % store.purge(a.project, a.older_than_days))


def parser():
    p = argparse.ArgumentParser(prog="gomhub")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func, help, root=True):
        s = sub.add_parser(name, help=help)
        s.set_defaults(func=func)
        if root:
            s.add_argument("--root", help="project folder (default: the connected one you are in)")
        return s

    s = add("connect", cmd_connect, "connect a project folder to a hub", root=False)
    s.add_argument("--root", required=True)
    s.add_argument("--url", required=True)
    s.add_argument("--project", required=True)
    s.add_argument("--share-excerpt", action="store_true",
                   help="without a status note, share the first 500 characters of Claude's final response")
    add("disconnect", cmd_disconnect, "remove hook, MCP server and local settings")
    for name in ("allow", "disallow"):
        s = add(name, cmd_allow, f"{name} files/folders (relative to the project)")
        s.add_argument("paths", nargs="+")
    add("preview", cmd_preview, "show what would be shared, without uploading")
    add("enable", cmd_toggle, "start sharing the approved scope")
    add("pause", cmd_toggle, "stop sharing")
    add("publish", lambda a: print(publisher.publish(project_root(a.root))), "publish now")
    add("status", cmd_status, "show scope, last publish and last failure")
    s = add("delete", lambda a: print(config.hub(config.load(project_root(a.root)))
                                      .delete_snapshot(a.snapshot_id)), "delete one of your snapshots")
    s.add_argument("snapshot_id")
    s = add("requests", cmd_requests, "list or close open requests")
    s.add_argument("--close", type=int, metavar="ID")

    db = os.environ.get("GOMHUB_DB", "gomhub.db")
    s = add("serve", lambda a: serve(a.host, a.port, a.db, a.keep), "run the hub server", root=False)
    s.add_argument("--host", default=os.environ.get("GOMHUB_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("GOMHUB_PORT", "8787")))
    s.add_argument("--db", default=db)
    s.add_argument("--keep", type=int, default=int(os.environ.get("GOMHUB_KEEP", "50")),
                   help="snapshots kept per person and project")
    s = add("admin", cmd_admin, "manage members and retention (on the server machine)", root=False)
    s.add_argument("--db", default=db)
    actions = s.add_subparsers(dest="action", required=True)
    x = actions.add_parser("add", help="add a member; prints their token once")
    x.add_argument("name")
    x.add_argument("--project", required=True)
    x.add_argument("--no-publish", action="store_true")
    x.add_argument("--no-read", action="store_true")
    for name in ("rotate", "revoke"):
        actions.add_parser(name).add_argument("name")
    actions.add_parser("list")
    x = actions.add_parser("purge", help="delete old snapshots and requests")
    x.add_argument("--project", required=True)
    x.add_argument("--older-than-days", type=float, required=True)

    s = sub.add_parser("hook")
    s.add_argument("--root", required=True)
    s.set_defaults(func=lambda a: publisher.hook(a.root))

    def mcp(a):
        from .mcp_server import run  # slow import; keep the hook fast
        run(Path(a.root).resolve())
    s = sub.add_parser("mcp")
    s.add_argument("--root", required=True)
    s.set_defaults(func=mcp)
    return p


def main():
    args = parser().parse_args()
    try:
        args.func(args)
    except (HubError, policy.PolicyError) as e:
        sys.exit(f"gomhub: {e}")
