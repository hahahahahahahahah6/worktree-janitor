"""Worktree claims and conservative pruning."""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional

CLAIM_FILENAME = "worktree-claim.json"


class GitError(RuntimeError):
    pass


def _git(repo_path: str, *args: str, check: bool = True) -> str:
    try:
        proc = subprocess.run(["git", "-C", repo_path, *args], capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(str(exc)) from exc
    if check and proc.returncode:
        raise GitError("git {} failed in {}: {}".format(
            " ".join(args), repo_path, proc.stderr.strip() or proc.stdout.strip()))
    return proc.stdout


def repo_root(path: str = ".") -> str:
    try:
        root = _git(path, "rev-parse", "--show-toplevel").strip()
    except GitError:
        root = _git(path, "rev-parse", "--absolute-git-dir").strip()
    return os.path.realpath(root)


@dataclass
class Worktree:
    path: str
    gitdir: str
    head: str
    branch: Optional[str]
    bare: bool
    locked: bool
    prunable: bool = False
    locked_reason: str = ""
    prunable_reason: str = ""
    main: Optional[bool] = None

    @property
    def is_main(self) -> bool:
        if self.main is not None:
            return self.main
        return bool(self.gitdir) and os.path.basename(os.path.dirname(self.gitdir)) != "worktrees"


def _gitdir_of(path: str) -> str:
    try:
        return _git(path, "rev-parse", "--absolute-git-dir").strip()
    except GitError:
        return ""


def list_worktrees(repo: str = ".") -> list[Worktree]:
    root = repo_root(repo)
    try:
        out = _git(root, "worktree", "list", "--porcelain", "-z")
        entries = out.split("\0")
    except GitError:
        entries = _git(root, "worktree", "list", "--porcelain").splitlines()
    common = _git(root, "rev-parse", "--git-common-dir").strip()
    common = os.path.realpath(os.path.join(root, common))
    records = []
    cur = {}
    for line in entries + [""]:
        if not line:
            if cur:
                records.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value
    result = []
    for i, item in enumerate(records):
        path = os.path.realpath(item.get("worktree", ""))
        gitdir = _gitdir_of(path)
        if not gitdir and "prunable" in item:
            admin = os.path.join(common, "worktrees")
            try:
                names = os.listdir(admin)
            except OSError:
                names = []
            for name in names:
                candidate = os.path.join(admin, name)
                try:
                    with open(os.path.join(candidate, "gitdir"), encoding="utf-8") as fh:
                        target = fh.read().strip()
                    if os.path.realpath(target) == os.path.realpath(os.path.join(path, ".git")):
                        gitdir = candidate
                        break
                except OSError:
                    continue
        branch = item.get("branch")
        if branch and branch.startswith("refs/heads/"):
            branch = branch[len("refs/heads/"):]
        result.append(Worktree(path, gitdir, item.get("HEAD", ""), branch,
                               "bare" in item, "locked" in item,
                               "prunable" in item, item.get("locked", ""),
                               item.get("prunable", ""), i == 0))
    return result


def claim_path(wt: Worktree) -> str:
    return os.path.join(wt.gitdir, CLAIM_FILENAME) if wt.gitdir else ""


def read_claim(wt: Worktree) -> Optional[dict]:
    path = claim_path(wt)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _pid(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not value.isdigit():
            return None
        value = int(value)
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and math.isfinite(value) and value > 0 and value.is_integer():
        return int(value)
    return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def _validate_stale(value):
    try:
        value = float(value)
    except (ValueError, TypeError):
        raise ValueError("stale_after_minutes must be finite and positive")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("stale_after_minutes must be finite and positive")
    return value


def claim_status(wt: Worktree, stale_after_minutes: float = 30.0) -> str:
    stale = _validate_stale(stale_after_minutes)
    path = claim_path(wt)
    if not path:
        return "missing"
    if not os.path.lexists(path):
        return "none"
    data = read_claim(wt)
    if data is None:
        return "corrupt"
    pid = _pid(data.get("pid"))
    raw = data.get("heartbeat")
    try:
        if isinstance(raw, bool):
            raise ValueError()
        ts = float(raw)
        if not math.isfinite(ts) or ts > time.time() + 300:
            return "corrupt"
    except (ValueError, TypeError, OverflowError):
        if isinstance(raw, str) or pid is None:
            return "corrupt"
        ts = None
    if pid is not None:
        return "active" if _pid_alive(pid) else "dead"
    return "active" if time.time() - ts <= stale * 60 else "dead"


def _find(path):
    root = repo_root(path)
    for wt in list_worktrees(root):
        if wt.path == root:
            return wt
    raise GitError("not a worktree: {}".format(path))


def _write(wt, data):
    path = claim_path(wt)
    if not path:
        raise GitError("worktree admin directory is missing")
    fd, tmp = tempfile.mkstemp(prefix=".worktree-claim-", dir=wt.gitdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def claim(worktree_path: str, session_id: str, note: str = "", pid: Optional[int] = None,
          *, record_pid: bool = True, force: bool = False) -> dict:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must not be blank")
    if pid is not None and _pid(pid) is None:
        raise ValueError("pid must be a positive integer")
    wt = _find(worktree_path)
    if wt.is_main or wt.bare:
        raise GitError("cannot claim main or bare worktree")
    old = read_claim(wt)
    if claim_status(wt) == "active" and old.get("session_id") != session_id and not force:
        raise GitError("worktree already has an active claim")
    now = time.time()
    data = {"session_id": session_id, "pid": (_pid(pid) if pid is not None else os.getpid()) if record_pid else None,
            "created": now, "heartbeat": now, "note": note}
    _write(wt, data)
    return data


def release(worktree_path: str) -> bool:
    path = claim_path(_find(worktree_path))
    if path and os.path.lexists(path):
        os.remove(path)
        return True
    return False


def heartbeat(worktree_path: str) -> dict:
    wt = _find(worktree_path)
    status = claim_status(wt)
    if status == "corrupt":
        raise GitError("cannot heartbeat corrupt claim")
    data = read_claim(wt)
    if data is None:
        raise GitError("worktree has no claim to heartbeat")
    pid = _pid(data.get("pid"))
    data["pid"] = pid if pid and _pid_alive(pid) else None
    data["heartbeat"] = time.time()
    _write(wt, data)
    return data


def is_dirty(wt: Worktree) -> bool:
    """Check tracked and untracked changes; unknown state is dirty."""
    if wt.bare:
        return False  # no working tree to be dirty
    if not os.path.isdir(wt.path):
        return True
    try:
        return bool(_git(wt.path, "status", "--porcelain", "--ignore-submodules=none").strip())
    except GitError:
        return True


def has_ignored_files(wt: Worktree) -> bool:
    if wt.bare:
        return False
    if not os.path.isdir(wt.path):
        return True
    try:
        out = _git(wt.path, "status", "--porcelain", "--ignored=traditional", "--ignore-submodules=none")
        return any(line.startswith("!! ") for line in out.splitlines())
    except GitError:
        return True


def is_merged(wt: Worktree, base_ref: Optional[str] = None) -> Optional[bool]:
    if not wt.head:
        return None
    try:
        cwd = wt.path if os.path.isdir(wt.path) else ""
        if not cwd and wt.gitdir:
            # Missing (prunable) worktree: run from the common git dir.
            common = os.path.dirname(os.path.dirname(wt.gitdir))
            if os.path.basename(os.path.dirname(wt.gitdir)) == "worktrees" and os.path.isdir(common):
                cwd = common
        if not cwd:
            return None
        if base_ref is None:
            root = repo_root(cwd)
            main = list_worktrees(root)[0]
            base_ref = main.head or _git(root, "rev-parse", "HEAD").strip()
        if not base_ref:
            return None
        proc = subprocess.run(["git", "-C", cwd, "merge-base", "--is-ancestor", wt.head, base_ref],
                              capture_output=True, timeout=60)
        return {0: True, 1: False}.get(proc.returncode)
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None


@dataclass
class PrunePlan:
    to_remove: list[Worktree] = field(default_factory=list)
    skipped_dirty: list[Worktree] = field(default_factory=list)
    skipped_active: list[Worktree] = field(default_factory=list)
    skipped_locked: list[Worktree] = field(default_factory=list)
    skipped_main: list[Worktree] = field(default_factory=list)
    skipped_unclaimed: list[Worktree] = field(default_factory=list)
    skipped_corrupt: list[Worktree] = field(default_factory=list)
    skipped_ignored: list[Worktree] = field(default_factory=list)
    skipped_unmerged: list[Worktree] = field(default_factory=list)
    skipped_missing: list[Worktree] = field(default_factory=list)


def _category(wt, include_unclaimed, stale, include_ignored, allow_unmerged):
    if wt.is_main or wt.bare: return "skipped_main"
    if wt.locked: return "skipped_locked"
    status = claim_status(wt, stale)
    if status == "active": return "skipped_active"
    if status == "corrupt": return "skipped_corrupt"
    if status == "missing" and not include_unclaimed: return "skipped_missing"
    if status == "none" and not include_unclaimed: return "skipped_unclaimed"
    if wt.prunable and not os.path.isdir(wt.path):
        if wt.branch is None and not allow_unmerged and is_merged(wt) is not True:
            return "skipped_unmerged"
        return "to_remove"
    if is_dirty(wt): return "skipped_dirty"
    if not include_ignored and has_ignored_files(wt): return "skipped_ignored"
    if wt.branch is None and not allow_unmerged and is_merged(wt) is not True: return "skipped_unmerged"
    return "to_remove"


def plan_prune(repo: str = ".", include_unclaimed: bool = False, stale_after_minutes: float = 30.0,
               include_ignored: bool = False, allow_unmerged: bool = False) -> PrunePlan:
    _validate_stale(stale_after_minutes)
    plan = PrunePlan()
    for wt in list_worktrees(repo):
        getattr(plan, _category(wt, include_unclaimed, stale_after_minutes, include_ignored, allow_unmerged)).append(wt)
    return plan


def prune(repo: str = ".", dry_run: bool = True, include_unclaimed: bool = False,
          stale_after_minutes: float = 30.0, include_ignored: bool = False,
          allow_unmerged: bool = False) -> dict:
    plan = plan_prune(repo, include_unclaimed, stale_after_minutes, include_ignored, allow_unmerged)
    report = {name: [wt.path for wt in getattr(plan, name)] for name in vars(plan) if name != "to_remove"}
    report.update(dry_run=dry_run, removed=[], errors=[], planned=[wt.path for wt in plan.to_remove])
    if not dry_run:
        for wt in plan.to_remove:
            try:
                current = next((w for w in list_worktrees(repo) if w.path == wt.path), None)
                if current is None:
                    report["errors"].append("{}: worktree disappeared".format(wt.path))
                    continue
                category = _category(current, include_unclaimed, stale_after_minutes, include_ignored, allow_unmerged)
                if category != "to_remove":
                    report[category].append(wt.path)
                    continue
                _git(repo, "worktree", "remove", wt.path)
                report["removed"].append(wt.path)
            except (GitError, OSError) as exc:
                report["errors"].append("{}: {}".format(wt.path, exc))
    return report
