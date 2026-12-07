"""Deleting entries from the queue: atomic, selective, and scheduler-aware."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobs.queue import (DONE, PENDING, RUNNING, QueueEntry, QueueStore,
                        commands as qcmd)


class FakeCtx:
    """The two attributes queue commands read: the store and the data dir."""

    def __init__(self, tmp_path: Path) -> None:
        self.data_dir = tmp_path
        self.queue = QueueStore(tmp_path / "queue.yaml")


def _entry(**kw) -> QueueEntry:
    base = dict(machine="alienware-m17", repo="bdp_benchmark",
                job="scripts/job_scripts/a.yaml")
    base.update(kw)
    return QueueEntry(**base)


def _seed(ctx: FakeCtx) -> tuple[QueueEntry, QueueEntry, QueueEntry]:
    a = ctx.queue.add(_entry(job="scripts/job_scripts/one.yaml"))
    b = ctx.queue.add(_entry(job="scripts/job_scripts/two.yaml"))
    c = ctx.queue.add(_entry(machine="other-host", job="scripts/job_scripts/three.yaml"))
    return a, b, c


def test_remove_many_is_atomic_and_persists(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, _ = _seed(ctx)
    removed = ctx.queue.remove_many([a])
    assert removed == 1
    # no temporary file left behind, and the document is readable again
    assert not (tmp_path / "queue.yaml.tmp").exists()
    reloaded = QueueStore(tmp_path / "queue.yaml")
    assert [e.id for e in reloaded.entries] == [b.id, _.id]
    assert reloaded.warnings == []


def test_remove_by_id_prefix(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, c = _seed(ctx)
    assert qcmd.remove(ctx, a.id[:6], assume_yes=True) == 0
    assert [e.id for e in ctx.queue.entries] == [b.id, c.id]


def test_remove_by_display_number(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, _ = _seed(ctx)
    # orders are 1,2,3; removing #2 must take the second entry only
    assert qcmd.remove(ctx, "#2", assume_yes=True) == 0
    assert [e.id for e in ctx.queue.entries] == [a.id, _.id]


def test_remove_by_machine_only_touches_that_machine(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, c = _seed(ctx)
    assert qcmd.remove(ctx, machine="other-host", assume_yes=True) == 0
    assert [e.id for e in ctx.queue.entries] == [a.id, b.id]
    assert c.id not in [e.id for e in ctx.queue.entries]


def test_running_entries_are_skipped_unless_forced(tmp_path):
    ctx = FakeCtx(tmp_path)
    a = ctx.queue.add(_entry(job="scripts/job_scripts/running.yaml"))
    a.status = RUNNING
    ctx.queue.save()
    b, _, _ = _seed(ctx)
    # without the flag the running entry stays and the call reports nothing done
    assert qcmd.remove(ctx, machine="alienware-m17", assume_yes=True) == 0
    assert a.id in [e.id for e in ctx.queue.entries]
    # with the flag it goes
    assert qcmd.remove(ctx, a.id, include_running=True, assume_yes=True) == 0
    assert a.id not in [e.id for e in ctx.queue.entries]


def test_refuses_while_a_scheduler_holds_the_lock(tmp_path):
    from jobs.queue.lock import scheduler_lock
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)
    with scheduler_lock(tmp_path / "queue.yaml.lock"):
        # the store must be untouched, and the caller told why
        assert qcmd.remove(ctx, a.id, assume_yes=True) == 1
    assert a.id in [e.id for e in ctx.queue.entries]
    assert a.id in [e.id for e in QueueStore(tmp_path / "queue.yaml").entries]


def test_recycled_pid_in_a_stale_lock_does_not_block(tmp_path):
    # flock is the authority: a dead scheduler's reused pid must not wedge the queue
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)
    (tmp_path / "queue.yaml.lock").write_text("pid 1\n")
    assert qcmd.remove(ctx, a.id, assume_yes=True) == 0
    assert a.id not in [e.id for e in ctx.queue.entries]


def test_other_mutators_refuse_while_a_scheduler_drains(tmp_path, monkeypatch):
    import types
    from jobs.queue.lock import scheduler_lock
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)
    monkeypatch.setattr(qcmd, "target_for",
                        lambda ctx, machine: types.SimpleNamespace(remote=None, project_root="/tmp"))
    monkeypatch.setattr(qcmd.catalog, "resolve_repo",
                        lambda *args, **kw: types.SimpleNamespace(
                            name="bdp_benchmark",
                            jobs=["scripts/job_scripts/a.yaml", "scripts/job_scripts/b.yaml",
                                  "scripts/job_scripts/ext.yaml"]))
    with scheduler_lock(tmp_path / "queue.yaml.lock"):
        # enqueue must work while the host is busy; the scheduler merges it
        assert qcmd.add(ctx, "alienware-m17", "bdp_benchmark",
                        "scripts/job_scripts/a.yaml") == 0
        assert qcmd.retry(ctx, a.id) == 1
        assert qcmd.clear(ctx) == 1
    assert len(QueueStore(tmp_path / "queue.yaml").entries) == 4


def test_non_interactive_remove_requires_yes(tmp_path, monkeypatch):
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)

    class NoTty:
        def isatty(self):
            return False

        def readline(self):
            raise AssertionError("must not prompt without a terminal")

    monkeypatch.setattr(sys, "stdin", NoTty())
    assert qcmd.remove(ctx, a.id) == 1
    assert a.id in [e.id for e in ctx.queue.entries]


def test_stale_lock_from_a_dead_pid_does_not_block(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)
    (tmp_path / "queue.yaml.lock").write_text("pid 999999\n")
    assert qcmd.remove(ctx, a.id, assume_yes=True) == 0
    assert a.id not in [e.id for e in ctx.queue.entries]


def test_dry_run_is_read_only_and_works_while_a_scheduler_drains(tmp_path):
    from jobs.queue.lock import scheduler_lock
    ctx = FakeCtx(tmp_path)
    a, _, _ = _seed(ctx)
    with scheduler_lock(tmp_path / "queue.yaml.lock"):
        assert qcmd.remove(ctx, a.id, dry_run=True) == 0
    assert a.id in [e.id for e in ctx.queue.entries]


def test_dry_run_removes_nothing(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, c = _seed(ctx)
    assert qcmd.remove(ctx, machine="other-host", assume_yes=True, dry_run=True) == 0
    assert len(ctx.queue.entries) == 3


def test_unknown_selector_is_an_error(tmp_path):
    ctx = FakeCtx(tmp_path)
    _seed(ctx)
    assert qcmd.remove(ctx, "nosuchid", assume_yes=True) == 1


def test_finished_entries_can_be_removed_by_selector(tmp_path):
    ctx = FakeCtx(tmp_path)
    a, b, _ = _seed(ctx)
    a.status = DONE
    ctx.queue.save()
    assert qcmd.remove(ctx, a.id, assume_yes=True) == 0
    assert [e.id for e in ctx.queue.entries] == [b.id, _.id]


def test_list_pending_shows_only_waiting_entries(tmp_path, capsys):
    ctx = FakeCtx(tmp_path)
    a, b, _ = _seed(ctx)
    a.status = DONE
    ctx.queue.save()
    assert qcmd.list_entries(ctx, only_pending=True) == 0
    out = capsys.readouterr().out
    assert "one.yaml" not in out          # finished, hidden
    assert "two.yaml" in out
    assert "three.yaml" in out            # pending on another machine is still listed
    assert "2 pending" in out


def test_machine_filter_works_for_remote_targets(tmp_path):
    """The queue is central: entries for another host's queue live in this file.

    Deleting "the remote machine's queue" is therefore the same operation as
    deleting a local one, selected by the entry's machine field.
    """
    peer = "sry-legion-y7000-iax10"
    ctx = FakeCtx(tmp_path)
    local = ctx.queue.add(_entry(machine="alienware-m17"))
    remote_a = ctx.queue.add(_entry(machine=peer, job="scripts/job_scripts/r1.yaml"))
    remote_b = ctx.queue.add(_entry(machine=peer, job="scripts/job_scripts/r2.yaml"))
    assert qcmd.remove(ctx, machine=peer, assume_yes=True) == 0
    survivors = [e.id for e in ctx.queue.entries]
    assert survivors == [local.id]
    assert remote_a.id not in survivors and remote_b.id not in survivors


def _patch_add_dependencies(monkeypatch):
    import types
    monkeypatch.setattr(qcmd, "target_for",
                        lambda ctx, machine: types.SimpleNamespace(remote=None, project_root="/tmp"))
    monkeypatch.setattr(qcmd.catalog, "resolve_repo",
                        lambda *args, **kw: types.SimpleNamespace(
                            name="bdp_benchmark",
                            jobs=["scripts/job_scripts/a.yaml", "scripts/job_scripts/b.yaml",
                                  "scripts/job_scripts/ext.yaml"]))


def test_add_reloads_the_document_before_writing(tmp_path, monkeypatch):
    """A mutation must not overwrite entries written since this ctx loaded."""
    _patch_add_dependencies(monkeypatch)
    ctx = FakeCtx(tmp_path)                       # loaded an empty queue
    external = QueueStore(tmp_path / "queue.yaml")
    external.add(_entry(job="scripts/job_scripts/ext.yaml"))

    assert qcmd.add(ctx, "alienware-m17", "bdp_benchmark",
                    "scripts/job_scripts/a.yaml") == 0
    entries = QueueStore(tmp_path / "queue.yaml").entries
    assert {e.job for e in entries} == {
        "scripts/job_scripts/ext.yaml", "scripts/job_scripts/a.yaml"}


def test_concurrent_adds_do_not_lose_an_entry(tmp_path, monkeypatch):
    import threading
    _patch_add_dependencies(monkeypatch)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(name: str) -> None:
        ctx = FakeCtx(tmp_path)                   # one store per "process"
        try:
            barrier.wait(5)
            assert qcmd.add(ctx, "alienware-m17", "bdp_benchmark",
                            f"scripts/job_scripts/{name}.yaml") == 0
        except BaseException as exc:              # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not errors
    entries = QueueStore(tmp_path / "queue.yaml").entries
    assert {e.job for e in entries} == {
        "scripts/job_scripts/a.yaml", "scripts/job_scripts/b.yaml"}


def test_merge_save_keeps_entries_added_by_another_process(tmp_path):
    """The long-lived scheduler must not overwrite an entry added meanwhile."""
    path = tmp_path / "queue.yaml"
    scheduler = QueueStore(path)          # loaded before the external add
    other = QueueStore(path)
    other.add(_entry(job="scripts/job_scripts/external.yaml"))
    scheduler.merge_save()
    jobs = {e.job for e in QueueStore(path).entries}
    assert "scripts/job_scripts/external.yaml" in jobs
