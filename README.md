# worktree-janitor 0.2.0

Clean up Git worktrees left behind by sessions that have ended. Python 3.9 or later and Git are required; there are no runtime dependencies.

## Install

```sh
python3 -m pip install worktree-janitor
```

## Quickstart

```sh
wtj list
wtj claim /path/to/worktree --session-id my-session
wtj heartbeat /path/to/worktree
wtj prune                    # preview
wtj prune --yes              # remove eligible worktrees
wtj release /path/to/worktree
```

You can also run `python3 -m worktree_janitor`. Use `--repo PATH` before the command to select a repository. Paths for claim, heartbeat and release can be inside the worktree.

CLI claims use a heartbeat by default. Refresh them with `heartbeat`; otherwise they become stale after `--stale-after` minutes (30 by default). Use `claim --pid N` for a long-lived owner process: its claim is active while that PID exists. The Python API `claim()` records the caller's PID by default; pass `record_pid=False` for a heartbeat claim. An active claim belonging to another session cannot be overwritten without `claim --force` or API `force=True`. A corrupt claim can be overwritten to recover it, or removed with `release`.

## Safety model

| State | Default behavior |
| --- | --- |
| Main or bare worktree | Skip |
| Locked | Skip |
| Active claim | Skip |
| Corrupt claim | Skip, including with `--include-unclaimed` |
| Unclaimed | Skip unless `--include-unclaimed` |
| Tracked or untracked changes | Skip |
| Ignored files | Skip unless `--include-ignored` |
| Detached HEAD with unmerged or unknown commits | Skip unless `--allow-unmerged` |
| Missing directory and unknown admin directory | Skip unless `--include-unclaimed` |
| Missing directory with claim | Apply claim rules; eligible metadata can be removed |

Each candidate is checked again before removal. Git errors leave worktrees alone. A branch worktree's branch survives removal. `is_dirty()` checks tracked and untracked changes, not ignored files; unknown state is dirty.

## Commands and options

- Global: `--repo PATH`, `--stale-after MINUTES`, `--version`.
- `list`: `--json`, `--stale-after MINUTES`.
- `claim PATH`: `--session-id ID`, `--note TEXT`, `--pid N`, `--force`.
- `heartbeat PATH` and `release PATH` refresh or remove a claim.
- `prune`: `--yes`, `--dry-run`, `--include-unclaimed`, `--include-ignored`, `--allow-unmerged`, `--stale-after MINUTES`, `--json`.

The subcommand's `--stale-after` overrides the global value. It must be finite and positive. Prune defaults to a dry run; `--dry-run` wins even with `--yes`. JSON prune output distinguishes planned and actually removed paths and lists skips and errors. Exit status is 0 on success, 1 on operational errors (including failed removals), and 2 for command-line argument errors.

## Differentiation

Two sane shapes for worktree hygiene: claim guards intercept at creation time and stop a session from touching a worktree another live session owns (prevention); worktree-janitor runs after the fact — it does not hook into your session runner or block anything, it scans, classifies, and one-shot prunes what is verifiably dead (janitor, not bouncer). The two compose: guard at creation, janitor on a cron or after a session fleet shuts down. Git's own `git worktree prune` only cleans stale administrative entries; worktree-janitor also tracks session claims and can remove eligible existing worktrees, while preserving work with ambiguous or unsafe state.

## Development

```sh
python3 -m pytest tests
```
