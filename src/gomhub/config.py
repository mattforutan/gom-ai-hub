"""Per-developer settings in ~/.gomhub (never inside the shared project repository)."""
import json
import os
import tempfile
from pathlib import Path

from .client import Hub, HubError
from .policy import sha256


def home():
    path = Path(os.environ.get("GOMHUB_HOME") or Path.home() / ".gomhub")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_json(path, data, mode=0o600):
    """Atomic replace, so a crash never leaves half a file."""
    path = Path(path).resolve()  # keep a symlinked settings file a symlink
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gomhub-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _config_path():
    return home() / "config.json"


def all_roots():
    try:
        return json.loads(_config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def load(root):
    conf = all_roots().get(str(Path(root).resolve()))
    if conf is None:
        raise HubError(f"{root} is not connected; run 'gomhub connect' first")
    return conf


def save(root, conf):
    """Store settings for a project root; conf=None removes them."""
    roots, key = all_roots(), str(Path(root).resolve())
    if conf is None:
        roots.pop(key, None)
    else:
        roots[key] = conf
    write_json(_config_path(), roots)


def state_path(root, suffix=".json"):
    return home() / ("state-" + sha256(str(Path(root).resolve()))[:16] + suffix)


def load_state(root):
    try:
        return json.loads(state_path(root).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def hub(conf, timeout=10):
    token = os.environ.get("GOMHUB_TOKEN") or conf["token"]
    return Hub(conf["url"], conf["project"], token, timeout)
