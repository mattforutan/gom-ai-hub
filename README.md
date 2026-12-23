# GOM AI Hub

Share unfinished, explicitly approved files between Claude Code users before anything is committed.
When Claude finishes a response, a Stop hook publishes a snapshot; teammates query it through MCP.

Snapshots are read-only context and can be stale. Git branches and reviews stay the way code is integrated.

## 1. Install (every Mac)

Needs Python 3.11+ (`brew install python@3.13`), Git and Claude Code.

```sh
cd /folder/that/contains/gom
git clone <this repository's URL> gom-ai-hub
cd gom-ai-hub
python3.13 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                                   # optional self-test, about 20 seconds
export PATH="$PWD/.venv/bin:$PATH"                    # this terminal only
```

Keep this folder where it is: the hook and MCP server run from it.

## 2. Start the hub (host Mac only)

```sh
mkdir -p ~/.gomhub && chmod 700 ~/.gomhub
export GOMHUB_DB=~/.gomhub/server.db
gomhub admin add HOST_NAME --project gom              # prints that person's token once
gomhub serve                                          # keep running; http://127.0.0.1:8787
```

Run `admin` commands in a second terminal with the same `GOMHUB_DB`. The hub is only available while this
Mac is awake and `serve` is running. If it is down, Claude carries on and shows a short warning.

## 3. Connect a Mac

Use `http://127.0.0.1:8787` on the host; use the team URL from step 4 on the others.

```sh
cd /path/to/gom
gomhub connect --root . --url HUB_URL --project gom   # asks for your token
gomhub allow Assets/Scripts/SomeFolder                # exactly what you agree to share
gomhub preview                                        # check the list; uploads nothing
gomhub enable
```

Restart Claude Code in that folder. Sharing is off, with an empty scope, until you do this.

`connect` changes nothing that Git tracks in your project. It adds a Stop hook to `~/.claude/settings.json`
(with a backup), registers `gom-hub` in Claude's local MCP scope, and adds `.gomhub-status.md` to
`.git/info/exclude`. Your token and scope live in `~/.gomhub/config.json`, readable only by you.
To set up the hook by hand, see `examples/claude-settings.json`.

## 4. Make it reachable by the team

The server speaks plain HTTP and refuses to listen beyond localhost. Clients refuse to send a token over
plain HTTP to another machine. The team has to choose one:

- **Private network (suggested):** for example, Tailscale on all Macs. On the host, run
  `tailscale serve --bg 8787` and use the `https://...ts.net` URL it prints. Do not use `funnel`, which is public.
- **HTTPS host:** run the hub on a server behind a TLS reverse proxy such as Caddy. In a container that only
  the proxy can reach, set `GOMHUB_ALLOW_NONLOCAL_BIND=1` and `GOMHUB_HOST=0.0.0.0`.

Then `gomhub admin add NAME --project gom` for each person, and send each token privately.
Check from the other Mac: `curl HUB_URL/healthz` returns `{"ok": true}`.

## 5. Two-person live test (before adding the third)

1. A, on a feature branch: approve one harmless file, change it without committing, and ask Claude anything.
   `gomhub status` should show a new snapshot.
2. B asks Claude: *"Use gom-hub to list updates, then show A's version of FILE."* Compare the content and time.
3. A changes the file again and gets another response. B should see two versions and a diff.
4. A stops the hub server and asks Claude something: Claude must finish normally, with a warning. Restart it.
5. Repeat 1-3 with the roles swapped.
6. Both run `git status`: only your own edits should appear. Now connect the third person.

## Everyday commands

Run these inside the project folder.

| Command | Does |
|---|---|
| `gomhub preview` / `status` | Show what would be shared / the last publish and failure |
| `gomhub pause` / `enable` | Stop / resume sharing |
| `gomhub allow PATH` / `disallow PATH` | Change the approved scope |
| `gomhub publish` | Publish now, without Claude |
| `gomhub delete SNAPSHOT_ID` | Delete one of your snapshots |
| `gomhub requests [--close ID]` | See or close requests. Nobody is notified automatically |
| `gomhub disconnect` | Uninstall: removes the hook, MCP server, token and scope |

MCP tools: `list_updates`, `get_snapshot`, `get_file`, `create_request`.

## What is shared

- Every approved, non-ignored text file, committed or not, plus branch, base commit, times and scope.
- A summary if there is one. The MCP server asks Claude to write a short note to `.gomhub-status.md` when it
  completes a task. A note is used once; without a new one the summary is empty.
  `connect --share-excerpt` opts in to using the first 500 characters of Claude's final response instead.
- Never the transcript.

Always excluded: credentials and `.env` files, `.git`, `.claude`, dependency and build folders, symlinks, binaries
and Git-ignored files. Unity `.meta` files are skipped unless approved by name. Limits: 200 files, 256 KB per file,
2 MB in total. If a file breaks a limit or looks like it contains a secret, the whole publish stops and the last
good snapshot stays available. The server repeats these checks. Secret scanning only catches common patterns, so
approve narrow folders.

## Access, retention and deletion

On the hub machine, with `GOMHUB_DB` set:

```sh
gomhub admin list
gomhub admin revoke NAME                              # takes effect immediately
gomhub admin rotate NAME                              # new token; then run connect again
gomhub admin add NAME --project gom --no-publish      # read-only (--no-read: publish-only)
gomhub admin purge --project gom --older-than-days 30
```

The hub keeps the newest 50 snapshots per person and project (`GOMHUB_KEEP`). Nothing expires by age unless you
run `purge`. Revoking someone does not delete their snapshots. Anyone who can read the database file can read the
shared code, so protect that Mac and its backups.
