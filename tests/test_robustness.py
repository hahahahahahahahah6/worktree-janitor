"""Regression tests for conservative worktree cleanup."""
import importlib
import json
import os
import shutil
import time

import pytest
from test_janitor import make_repo, add_worktree, find_wt, _git, dead_pid
from worktree_janitor import cli, core


def test_cli_claim_and_owner(tmp_path):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    assert cli.main(['claim', path, '--session-id', 'a']) == 0
    wt = find_wt(repo, path)
    assert core.read_claim(wt)['pid'] is None
    assert core.claim_status(wt) == 'active'
    assert wt not in core.plan_prune(repo).to_remove
    assert cli.main(['claim', path, '--session-id', 'b']) == 1
    assert cli.main(['claim', path, '--session-id', 'a']) == 0
    assert cli.main(['claim', path, '--session-id', 'b', '--force', '--pid', str(dead_pid())]) == 0
    assert core.claim_status(wt) == 'dead'
    with pytest.raises(core.GitError):
        core.claim(repo, 'main')


def test_subdir_and_corrupt(tmp_path):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    sub = os.path.join(path, 'sub')
    os.mkdir(sub)
    core.claim(sub, 'a', record_pid=False)
    core.heartbeat(sub)
    wt = find_wt(repo, path)
    with open(core.claim_path(wt), 'w') as f:
        f.write('{')
    assert core.claim_status(wt) == 'corrupt'
    assert wt.path in core.prune(repo, include_unclaimed=True)['skipped_corrupt']
    with pytest.raises(core.GitError, match='corrupt'):
        core.heartbeat(sub)
    assert core.release(sub)


def test_claim_validation(tmp_path):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    wt = find_wt(repo, path)
    for heartbeat in ('bad', float('nan'), time.time() + 400):
        with open(core.claim_path(wt), 'w') as f:
            json.dump({'pid': None, 'heartbeat': heartbeat}, f)
        assert core.claim_status(wt) == 'corrupt'
    for pid, expected in [(True, 'active'), (str(dead_pid()), 'dead')]:
        with open(core.claim_path(wt), 'w') as f:
            json.dump({'pid': pid, 'heartbeat': str(time.time())}, f)
        assert core.claim_status(wt) == expected
    for value in (True, 0, -1, 'bad'):
        with pytest.raises(ValueError):
            core.claim(path, 'a', pid=value)


def test_ignored_and_missing(tmp_path):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    with open(os.path.join(repo, '.git', 'info', 'exclude'), 'a') as f:
        f.write('\n.env\n')
    with open(os.path.join(path, '.env'), 'w') as f:
        f.write('secret')
    core.claim(path, 'a', pid=dead_pid())
    wt = find_wt(repo, path)
    assert not core.is_dirty(wt)
    assert path in core.prune(repo)['skipped_ignored']
    report = core.prune(repo, dry_run=False, include_ignored=True)
    assert path in report['removed']
    path = add_worktree(repo, 'missing', 'missing-branch')
    core.claim(path, 'a', record_pid=False)
    shutil.rmtree(path)
    wt = find_wt(repo, path)
    assert wt.prunable and not wt.is_main and os.path.isabs(core.claim_path(wt))
    assert core.is_dirty(wt)
    assert path in core.prune(repo)['skipped_active']
    with open(core.claim_path(wt), 'w') as f:
        json.dump({'pid': dead_pid(), 'heartbeat': time.time()}, f)
    assert path in core.prune(repo, dry_run=False)['removed']


def test_detached_and_branch(tmp_path):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    assert find_wt(repo, path).branch == 'feature'
    _git(path, 'checkout', '--detach')
    with open(os.path.join(path, 'new'), 'w') as f:
        f.write('new')
    _git(path, 'add', 'new')
    _git(path, 'commit', '-m', 'new')
    core.claim(path, 'a', pid=dead_pid())
    assert path in core.prune(repo)['skipped_unmerged']
    assert path in core.prune(repo, dry_run=False, allow_unmerged=True)['removed']
    path2 = os.path.join(os.path.dirname(repo), 'merged')
    _git(repo, 'worktree', 'add', '--detach', path2, 'HEAD')
    core.claim(path2, 'b', pid=dead_pid())
    assert path2 in core.prune(repo, dry_run=False)['removed']


def test_bare_and_cli_validation(tmp_path, capsys):
    repo = make_repo(tmp_path)
    bare = str(tmp_path / 'bare.git')
    _git(str(tmp_path), 'clone', '--bare', repo, bare)
    assert core.list_worktrees(bare)[0].bare
    path = str(tmp_path / 'linked')
    _git(bare, 'worktree', 'add', '-b', 'linked', path)
    core.claim(path, 'a', pid=dead_pid())
    assert path in core.prune(bare, dry_run=False)['removed']
    with pytest.raises(ValueError):
        core.plan_prune(repo, stale_after_minutes=float('nan'))
    with pytest.raises(SystemExit):
        cli.main(['list', '--stale-after', '0'])
    assert cli.main(['--repo', repo, 'list', '--stale-after', '2', '--json']) == 0
    assert cli.main(['--repo', str(tmp_path / 'bad'), 'list']) == 1
    assert 'Traceback' not in capsys.readouterr().err
    importlib.import_module('worktree_janitor.__main__')


def test_failed_removal_output(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    path = add_worktree(repo, 'wt', 'feature')
    core.claim(path, 'a', pid=dead_pid())
    original = core._git
    def fail(repo, *args, **kwargs):
        if args[:2] == ('worktree', 'remove'):
            raise core.GitError('failure')
        return original(repo, *args, **kwargs)
    monkeypatch.setattr(core, '_git', fail)
    assert cli.main(['--repo', repo, 'prune', '--yes']) == 1
    assert 'removed:' not in capsys.readouterr().out
