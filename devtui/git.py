import os
from pathlib import Path
import subprocess


def current_branch(path: Path) -> str:
    """Read the checkout on disk, including unborn branches and detached HEADs."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    options = dict(cwd=path, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                   start_new_session=True, timeout=2)
    try:
        ref = subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], **options)
        if ref.returncode == 0:
            # --short can produce heads/<branch> when a tag has the same name.
            return ref.stdout.strip().removeprefix("refs/heads/") or "-"
        # A non-symbolic HEAD returns 1. Fatal errors (e.g. no repository)
        # cannot produce a commit, so avoid starting another Git process.
        if ref.returncode == 1:
            result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], **options)
            if result.returncode == 0 and (commit := result.stdout.strip()):
                return f"detached@{commit}"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "-"
