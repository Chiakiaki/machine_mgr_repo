"""`job status` covers the three states a user sees: queued, running, finished."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobs import cli as job_cli
from jobs.queue import QueueEntry, QueueStore
from jobs.tracker import Run, RunStore


class Ctx:
    def __init__(self, tmp_path: Path) -> None:
        self.data_dir = tmp_path
        self.queue = QueueStore(tmp_path / "queue.yaml")
        self.runs = RunStore(tmp_path / "jobs.yaml")
        self.submissions = None


def _local_ctx(tmp_path, monkeypatch) -> Ctx:
    ctx = Ctx(tmp_path)
    ctx.queue.add(QueueEntry(machine="host-a", repo="r", job="queued.yaml",
                             status="pending"))
    ctx.runs.add(Run(id="run-finished", machine="host-a", job="finished.yaml",
                     status="finished", exit_code=0))
    ctx.runs.add(Run(id="run-running", machine="host-a", job="running.yaml",
                     status="running"))
    # Local status refreshes runs over ssh; there is no target in this test.
    monkeypatch.setattr(job_cli, "target_for",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    return ctx


def test_local_default_shows_all_three_states(tmp_path, monkeypatch, capsys):
    ctx = _local_ctx(tmp_path, monkeypatch)
    assert job_cli.cmd_status(ctx, None, None) == 0
    out = capsys.readouterr().out
    assert "queued" in out
    assert "run-running" in out and "run-finished" in out
    assert "run-running" in out and "run-finished" in out


def test_local_runs_only_hides_queued(tmp_path, monkeypatch, capsys):
    ctx = _local_ctx(tmp_path, monkeypatch)
    assert job_cli.cmd_status(ctx, None, None, runs_only=True) == 0
    out = capsys.readouterr().out
    assert "queued" not in out
    assert "run-running" in out and "run-finished" in out


def test_local_state_filter(tmp_path, monkeypatch, capsys):
    ctx = _local_ctx(tmp_path, monkeypatch)
    assert job_cli.cmd_status(ctx, None, None, state="queued") == 0
    out = capsys.readouterr().out
    assert "queued" in out and "run-running" not in out and "run-finished" not in out
    assert job_cli.cmd_status(ctx, None, None, state="running") == 0
    out = capsys.readouterr().out
    assert "run-running" in out and "queued" not in out and "run-finished" not in out


def test_local_json_stays_a_runs_list(tmp_path, monkeypatch, capsys):
    ctx = _local_ctx(tmp_path, monkeypatch)
    assert job_cli.cmd_status(ctx, None, None, json_output=True) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["id"] for row in rows} == {"run-running", "run-finished"}


def _aggregate_results() -> list[dict]:
    return [{
        "machine": "host-a",
        "runs": [
            {"id": "run-running", "job": "running.yaml", "status": "running", "exit_code": None},
            {"id": "run-finished", "job": "finished.yaml", "status": "finished", "exit_code": 0},
        ],
        "pending": [{"id": "q-entry", "job": "queued.yaml", "status": "pending"}],
        "error": "",
    }]


def _patch_aggregate(monkeypatch):
    from jobs import aggregate

    def fake_collect(ctx, include_pending=False, timeout=12.0):
        results = copy.deepcopy(_aggregate_results())
        if not include_pending:
            for item in results:
                item["pending"] = []
        return results

    monkeypatch.setattr(aggregate, "collect", fake_collect)


def test_all_machines_default_includes_queued(tmp_path, monkeypatch, capsys):
    _patch_aggregate(monkeypatch)
    assert job_cli.cmd_status(Ctx(tmp_path), None, None, all_machines=True) == 0
    out = capsys.readouterr().out
    assert "q-entry" in out and "queued" in out
    assert "run-running" in out and "run-finished" in out


def test_all_machines_runs_only_and_state_filters(tmp_path, monkeypatch, capsys):
    _patch_aggregate(monkeypatch)
    ctx = Ctx(tmp_path)
    assert job_cli.cmd_status(ctx, None, None, all_machines=True, runs_only=True) == 0
    out = capsys.readouterr().out
    assert "q-entry" not in out and "run-finished" in out

    assert job_cli.cmd_status(ctx, None, None, all_machines=True, state="queued") == 0
    out = capsys.readouterr().out
    assert "q-entry" in out and "run-running" not in out and "run-finished" not in out

    assert job_cli.cmd_status(ctx, None, None, all_machines=True, state="finished") == 0
    out = capsys.readouterr().out
    assert "run-finished" in out and "run-running" not in out and "q-entry" not in out


def test_all_machines_json_carries_pending(tmp_path, monkeypatch, capsys):
    _patch_aggregate(monkeypatch)
    assert job_cli.cmd_status(Ctx(tmp_path), None, None, all_machines=True,
                              json_output=True) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["pending"][0]["id"] == "q-entry"
    assert {r["id"] for r in rows[0]["runs"]} == {"run-running", "run-finished"}
