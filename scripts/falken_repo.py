"""Read host approval before automatic verification or lint can run checkout code."""

import json
import os
from pathlib import Path
import stat
import sys


def permissions(root):
    """Only the current user's file outside this checkout may grant access."""
    home = Path.home().resolve()
    directory = home / ".falken"
    policy = directory / "trusted-repos.json"
    if root in policy.parents or root == policy:
        return {}
    try:
        for path, kind in ((directory, stat.S_ISDIR), (policy, stat.S_ISREG)):
            info = path.lstat()
            if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return {}
        records = json.loads(policy.read_text())
        entry = records.get(str(root)) if isinstance(records, dict) else None
        return entry if isinstance(entry, dict) and entry.get("verify") is True else {}
    except (OSError, ValueError, RecursionError):
        return {}


def checkout(cwd):
    if not cwd:
        return None
    start = Path(cwd).resolve()
    for root in (start, *start.parents):
        if (root / ".git").exists():
            return root
    return None


def gated_repo(cwd):
    root = checkout(cwd)
    if not root:
        return None
    grant = permissions(root)
    if not grant:
        return None
    manifest = root / "package.json"
    if not manifest.exists() and not manifest.is_symlink():
        return None
    if not manifest.is_file():
        raise ValueError("unreadable manifest")
    data = json.loads(manifest.read_text())
    if not isinstance(data, dict):
        raise ValueError("invalid manifest")
    return (root, grant, data) if "falken" in data else None


# Homebrew's prefix can itself be the brew Git checkout. Its command and package
# directories are host installation paths. Other repositories under the prefix,
# including taps and separately cloned projects, remain ordinary checkouts.
BREW_PREFIXES = {Path("/opt/homebrew"), Path("/usr/local"), Path("/home/linuxbrew/.linuxbrew")}
BREW_INSTALL_DIRS = {"bin", "sbin", "Cellar", "Caskroom"}

# External names invoked by the lifecycle hooks, state writer and verify runner.
# Inspect only these symlinks. A host bin directory can contain personal links to
# many unrelated project scripts which are never selected by a hook.
HOOK_COMMANDS = ("awk", "bash", "cat", "cksum", "cut", "date", "dirname", "env", "find",
                 "grep", "head", "ls", "mkdir", "node", "npm", "op", "ps", "python3",
                 "rm", "sh", "tail", "tmux", "tr")


def host_location(path):
    root = checkout(path)
    if not root:
        return True
    if root not in BREW_PREFIXES:
        return False
    parts = path.relative_to(root).parts
    return bool(parts and parts[0] in BREW_INSTALL_DIRS) or parts[:2] == ("lib", "node_modules")


def host_path():
    paths = []
    for item in os.get_exec_path():
        path = Path(item)
        if not path.is_absolute():
            continue
        try:
            directory = path.resolve(strict=True)
            if not directory.is_dir() or not host_location(directory):
                continue
            # A resolved path must still encode as just one PATH entry.
            if os.pathsep in str(directory) or "\n" in str(directory):
                continue
            commands = (directory / name for name in HOOK_COMMANDS)
            if any(not host_location(cmd.resolve()) for cmd in commands if cmd.is_symlink()):
                continue
        except (OSError, RuntimeError):
            continue
        if str(directory) not in paths:
            paths.append(str(directory))
    return os.pathsep.join(paths) or os.defpath


def command_environment():
    # Never export the hook process's credentials, agents or shell startup settings.
    env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "LANG", "LC_ALL")
           if key in os.environ}
    env["PATH"] = host_path()
    return env


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--hook-path" and len(sys.argv) == 2:
            print(host_path())
            sys.exit(0)
        if sys.argv[1:] != ["--stop-root"]:
            sys.exit(3)
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            sys.exit(3)
        repo = gated_repo(payload.get("cwd"))
    except (OSError, ValueError, TypeError, RuntimeError):
        sys.exit(3)
    if repo:
        # A directory separator keeps trailing newlines in the name intact when
        # the shell captures stdout. The verifier accepts this equivalent path.
        print(str(repo[0]) + "/")
        sys.exit(0)
    sys.exit(4)
