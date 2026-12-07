"""Handoff: enqueue through the target's own machine_mgr, never its queue file."""

from __future__ import annotations

import json
import shlex
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobs import aggregate, handoff
from jobs.queue import commands as qcmd
from jobs.queue.store import QueueStore
from jobs.submissions import Submission, SubmissionStore


class ScriptedRemote:
    """Records commands and answers them by substring."""

    def __init__(self, enqueue: dict | None = None, listing: list | None = None,
                 enqueue_code: int = 0, enqueue_err: str = ""):
        self.commands: list[str] = []
        self.client_id = ""
        self.enqueue = enqueue
        self.listing = listing
        self.enqueue_code = enqueue_code
        self.enqueue_err = enqueue_err

    def try_run(self, command: str, timeout: float = 60):
        self.commands.append(command)
        if "queue add" in command:
            parts = shlex.split(command)
            if "--client-id" in parts:
                self.client_id = parts[parts.index("--client-id") + 1]
            if self.enqueue_code:
                return self.enqueue_code, "", self.enqueue_err
            data = dict(self.enqueue or {})
            data.setdefault("client_id", self.client_id)
            return 0, json.dumps(data), ""
        if "queue list" in command:
            rows = self.listing or []
            rows = [dict(row, client_id=self.client_id) for row in rows]
            return 0, json.dumps(rows), ""
        return 0, "scheduler already running", ""


def _target(remote, name: str = "host-b"):
    return types.SimpleNamespace(
        machine=types.SimpleNamespace(display=name, mac="aa:bb:cc:dd:ee:01"),
        project_root="/home/u/project", remote=remote)


class FakeCtx:
    def __init__(self, tmp_path: Path):
        self.data_dir = tmp_path
        self.local_project_root = str(tmp_path)
        self.submissions = SubmissionStore(tmp_path / "submissions.yaml")


def test_handoff_invokes_target_cli_and_records_ledger(tmp_path, monkeypatch):
    remote = ScriptedRemote(enqueue={"id": "q1", "order": 1, "machine": "host-b",
                                     "repo": "r", "job": "j.yaml", "status": "pending",
                                     "expect_head": "abc1234"})
    ctx = FakeCtx(tmp_path)
    monkeypatch.setattr(handoff, "target_for", lambda c, n: _target(remote))
    record = handoff.handoff(ctx, "host-b", "r", "j.yaml", expect_head="abc1234")
    joined = "\n".join(remote.commands)
    assert "queue add self r j.yaml --json" in joined
    assert "--expect-head abc1234" in joined
    assert "queue run --detach" in joined
    assert record.entry_id == "q1"
    assert ctx.submissions.get(record.client_id) is not None


def test_handoff_refuses_without_a_commit_to_pin(tmp_path, monkeypatch):
    ctx = FakeCtx(tmp_path)
    monkeypatch.setattr(handoff, "target_for", lambda c, n: _target(ScriptedRemote()))
    with pytest.raises(RuntimeError):
        handoff.handoff(ctx, "host-b", "r", "j.yaml")


def test_handoff_surfaces_the_targets_refusal(tmp_path, monkeypatch):
    remote = ScriptedRemote(enqueue_code=2,
                            enqueue_err="expected commit deadbee but this host has cafebabe")
    ctx = FakeCtx(tmp_path)
    monkeypatch.setattr(handoff, "target_for", lambda c, n: _target(remote))
    with pytest.raises(RuntimeError, match="expected commit"):
        handoff.handoff(ctx, "host-b", "r", "j.yaml", expect_head="deadbee")


def test_handoff_wait_records_the_run_id(tmp_path, monkeypatch):
    remote = ScriptedRemote(enqueue={"id": "q1", "order": 1, "repo": "r",
                                     "job": "j.yaml", "status": "pending"},
                            listing=[{"id": "q1", "run_id": "run-1", "status": "running"}])
    ctx = FakeCtx(tmp_path)
    monkeypatch.setattr(handoff, "target_for", lambda c, n: _target(remote))
    record = handoff.handoff(ctx, "host-b", "r", "j.yaml", expect_head="abc1234",
                             wait=True, wait_timeout=5)
    assert record.run_id == "run-1"
    assert ctx.submissions.by_run("run-1").client_id == record.client_id


def test_aggregate_merges_run_lists_and_reports_unreachable(monkeypatch):
    good = types.SimpleNamespace(display="host-a", mac="aa:bb:cc:dd:ee:02")
    bad = types.SimpleNamespace(display="host-b", mac="aa:bb:cc:dd:ee:03")
    ctx = types.SimpleNamespace()
    monkeypatch.setattr(aggregate, "visible_machines", lambda c: [good, bad])

    remote = ScriptedRemote()
    remote.try_run = lambda command, timeout=60: (0, json.dumps([
        {"id": "r1", "machine": "host-a", "job": "j.yaml", "status": "finished",
         "exit_code": 0}]), "")

    def fake_target(_ctx, name):
        if name == "host-a":
            return _target(remote, "host-a")
        raise RuntimeError("offline")
    monkeypatch.setattr(aggregate, "target_for", fake_target)
    monkeypatch.setattr(aggregate, "machine_mgr_command", lambda t: "/mgr")
    results = aggregate.collect(ctx)
    assert results[0]["runs"][0]["id"] == "r1"
    assert "offline" in results[1]["error"]


def test_queue_add_self_pins_commit_and_is_idempotent(tmp_path, monkeypatch, capsys):
    ctx = types.SimpleNamespace(
        data_dir=tmp_path,
        queue=QueueStore(tmp_path / "queue.yaml"),
        self_machine=lambda: types.SimpleNamespace(display="me"),
        is_self=lambda m: True,
    )

    class Backend:
        def git_head(self, path):
            return "abc1234"

    target = types.SimpleNamespace(
        machine=types.SimpleNamespace(display="me", mac="aa:bb:cc:dd:ee:04"),
        project_root="/tmp", remote=Backend())
    repo = types.SimpleNamespace(name="r", path="/tmp/r", jobs=["j.yaml"])
    monkeypatch.setattr(qcmd, "target_for", lambda c, n: target)
    monkeypatch.setattr(qcmd.catalog, "resolve_repo", lambda *a, **k: repo)

    assert qcmd.add(ctx, "self", "r", "j.yaml", expect_head="abc1234",
                    client_id="c1", json_output=True) == 0
    first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert first["client_id"] == "c1"
    assert first["expect_head"] == "abc1234"

    assert qcmd.add(ctx, "self", "r", "j.yaml", expect_head="abc1234",
                    client_id="c1", json_output=True) == 0
    second = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert second["id"] == first["id"]
    assert len(ctx.queue.entries) == 1


def test_queue_add_refuses_commit_mismatch(tmp_path, monkeypatch, capsys):
    ctx = types.SimpleNamespace(
        data_dir=tmp_path,
        queue=QueueStore(tmp_path / "queue.yaml"),
        self_machine=lambda: types.SimpleNamespace(display="me"),
        is_self=lambda m: True,
    )

    class Backend:
        def git_head(self, path):
            return "cafebabe"

    target = types.SimpleNamespace(
        machine=types.SimpleNamespace(display="me", mac="aa:bb:cc:dd:ee:05"),
        project_root="/tmp", remote=Backend())
    repo = types.SimpleNamespace(name="r", path="/tmp/r", jobs=["j.yaml"])
    monkeypatch.setattr(qcmd, "target_for", lambda c, n: target)
    monkeypatch.setattr(qcmd.catalog, "resolve_repo", lambda *a, **k: repo)
    assert qcmd.add(ctx, "self", "r", "j.yaml", expect_head="deadbee",
                    json_output=True) == 2
    assert "expected commit" in capsys.readouterr().err
    assert len(ctx.queue.entries) == 0


def test_service_unit_keeps_jobs_alive_on_stop():
    text = qcmd.service_unit_text(30, "/path/machine_mgr", "/path/repo")
    assert "KillMode=process" in text
    assert "--poll 30" in text
    assert "WantedBy=default.target" in text


def test_entry_hint_explains_a_queue_entry_without_run_id(tmp_path):
    from jobs import cli as job_cli
    ctx = FakeCtx(tmp_path)
    ctx.submissions.add(Submission(client_id="c1", machine="host-b", repo="r",
                                   job="j.yaml", entry_id="q1"))
    hint = job_cli._entry_hint(ctx, "q1")
    assert "queue entry on host-b" in hint
    assert "no run id yet" in hint
    assert job_cli._entry_hint(ctx, "q2") == ""
